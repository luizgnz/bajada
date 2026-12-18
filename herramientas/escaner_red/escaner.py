#!/usr/bin/env python3
"""Escáner de red local y Bluetooth para identificar dispositivos cercanos.

Uso rápido:
    python escaner.py red                 # dispositivos conectados a tu red
    python escaner.py bt                  # dispositivos Bluetooth cercanos
    python escaner.py rastrear --buscar iphone   # modo frío/caliente
    python escaner.py                     # red + Bluetooth

Solo escanea redes propias o en las que tengas autorización.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures as cf
import csv
import io
import ipaddress
import os
import platform
import random
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

SISTEMA = platform.system()  # "Windows", "Darwin", "Linux"

# ---------------------------------------------------------------------------
# Utilidades de MAC y base de fabricantes (OUI)
# ---------------------------------------------------------------------------

MAC_RE = re.compile(r"(?<![0-9A-Fa-f])((?:[0-9A-Fa-f]{1,2}[:-]){5}[0-9A-Fa-f]{1,2})(?![0-9A-Fa-f])")
IP_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")

FUENTES_OUI = (
    # Lista de nmap en GitHub: estable, sin bloqueos y con bloques /28 y /36.
    ("nmap", "https://raw.githubusercontent.com/nmap/nmap/master/nmap-mac-prefixes"),
    # Wireshark: incluye nombres cortos y bloques /28 y /36.
    ("manuf", "https://www.wireshark.org/download/automated/data/manuf"),
    # Registro oficial de la IEEE (solo bloques /24).
    ("ieee", "https://standards-oui.ieee.org/oui/oui.csv"),
)


def normalizar_mac(mac: str) -> str:
    partes = re.split(r"[:-]", mac.strip())
    return ":".join(p.zfill(2).upper() for p in partes)


def mac_aleatoria(mac: str) -> bool:
    """True si la MAC es "administrada localmente": típico de la MAC privada
    que usan iPhone, Android y Windows 11 en cada red Wi-Fi."""
    return bool(int(normalizar_mac(mac)[:2], 16) & 0x02)


def mac_es_grupo(mac: str) -> bool:
    """Multicast o broadcast: no son dispositivos."""
    return bool(int(normalizar_mac(mac)[:2], 16) & 0x01)


def carpeta_cache() -> Path:
    if SISTEMA == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    elif SISTEMA == "Darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    carpeta = base / "escaner_red"
    carpeta.mkdir(parents=True, exist_ok=True)
    return carpeta


def parsear_manuf(texto: str) -> dict[tuple[int, str], str]:
    """Formato Wireshark: 'AA:BB:CC<tab>Corto<tab>Nombre largo' o 'AA:BB:CC:D0:00:00/28 ...'."""
    tabla: dict[tuple[int, str], str] = {}
    for linea in texto.splitlines():
        if not linea or linea.startswith("#"):
            continue
        campos = linea.split("\t")
        if len(campos) < 2:
            continue
        prefijo, _, bits = campos[0].partition("/")
        hexa = prefijo.replace(":", "").replace("-", "").upper()
        bits_n = int(bits) if bits else len(hexa) * 4
        nombre = (campos[2] if len(campos) > 2 and campos[2] else campos[1]).strip()
        tabla[(bits_n, hexa[: bits_n // 4])] = nombre
    return tabla


def parsear_nmap(texto: str) -> dict[tuple[int, str], str]:
    """Formato nmap-mac-prefixes: 'AABBCC Fabricante' (prefijos de 6, 7 o 9 dígitos)."""
    tabla: dict[tuple[int, str], str] = {}
    for linea in texto.splitlines():
        prefijo, _, nombre = linea.strip().partition(" ")
        if prefijo.startswith("#") or not nombre or not re.fullmatch(r"[0-9A-Fa-f]{6,9}", prefijo):
            continue
        tabla[(len(prefijo) * 4, prefijo.upper())] = nombre.strip()
    return tabla


def parsear_ieee_csv(texto: str) -> dict[tuple[int, str], str]:
    tabla: dict[tuple[int, str], str] = {}
    for fila in csv.DictReader(io.StringIO(texto)):
        hexa = (fila.get("Assignment") or "").upper()
        nombre = (fila.get("Organization Name") or "").strip()
        if len(hexa) == 6 and nombre:
            tabla[(24, hexa)] = nombre
    return tabla


class BaseFabricantes:
    def __init__(self, tabla: dict[tuple[int, str], str] | None = None):
        self.tabla = tabla or {}

    @classmethod
    def cargar(cls, actualizar: bool = False) -> "BaseFabricantes":
        cache = carpeta_cache()
        for tipo, url in FUENTES_OUI:
            archivo = cache / f"oui_{tipo}.txt"
            vieja = archivo.exists() and time.time() - archivo.stat().st_mtime > 90 * 86400
            if actualizar or not archivo.exists() or vieja:
                try:
                    pedido = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 escaner-red"})
                    with urllib.request.urlopen(pedido, timeout=20) as r:
                        archivo.write_bytes(r.read())
                except Exception as e:  # sin internet o servidor caído
                    print(f"  (no se pudo descargar la base de fabricantes de {url}: {e})", file=sys.stderr)
            if archivo.exists():
                texto = archivo.read_text(encoding="utf-8", errors="replace")
                lector = {"nmap": parsear_nmap, "manuf": parsear_manuf, "ieee": parsear_ieee_csv}[tipo]
                tabla = lector(texto)
                if tabla:
                    return cls(tabla)
                archivo.unlink(missing_ok=True)  # descarga inválida (p. ej. una página de bloqueo)
        print("  (sin base de fabricantes: se mostrará 'desconocido')", file=sys.stderr)
        return cls()

    def buscar(self, mac: str) -> str | None:
        hexa = normalizar_mac(mac).replace(":", "")
        for bits in (36, 28, 24):  # el prefijo más largo gana (nmap usa 9, 7 y 6 dígitos)
            nombre = self.tabla.get((bits, hexa[: bits // 4]))
            if nombre:
                return nombre
        return None


# ---------------------------------------------------------------------------
# Descubrimiento en la red local
# ---------------------------------------------------------------------------


def ip_local() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # UDP: no envía paquetes, solo elige la interfaz
        return s.getsockname()[0]
    finally:
        s.close()


def ping(ip: str) -> None:
    if SISTEMA == "Windows":
        cmd = ["ping", "-n", "1", "-w", "700", ip]
    elif SISTEMA == "Darwin":
        cmd = ["ping", "-c", "1", "-t", "1", ip]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


def parsear_tabla_arp(texto: str) -> dict[str, str]:
    """Extrae pares IP -> MAC de la salida de `arp -a` (Windows/macOS/Linux) o `ip neigh`."""
    resultado: dict[str, str] = {}
    for linea in texto.splitlines():
        ip = IP_RE.search(linea)
        mac = MAC_RE.search(linea)
        if not ip or not mac:
            continue
        mac_n = normalizar_mac(mac.group(1))
        if mac_n in ("00:00:00:00:00:00", "FF:FF:FF:FF:FF:FF") or mac_es_grupo(mac_n):
            continue
        resultado[ip.group(1)] = mac_n
    return resultado


def leer_tabla_arp() -> dict[str, str]:
    comandos = [["ip", "neigh"], ["arp", "-an"]] if SISTEMA == "Linux" else [["arp", "-a"]]
    for cmd in comandos:
        try:
            salida = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10).stdout
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        tabla = parsear_tabla_arp(salida)
        if tabla:
            return tabla
    return {}


# --- Nombres: DNS inverso, mDNS (Bonjour) y NetBIOS ---------------------------


def _codificar_nombre_dns(nombre: str) -> bytes:
    return b"".join(bytes([len(p)]) + p.encode() for p in nombre.split(".") if p) + b"\x00"


def _leer_nombre_dns(datos: bytes, pos: int) -> tuple[str, int]:
    """Devuelve (nombre, posición tras el nombre), siguiendo punteros de compresión."""
    etiquetas: list[str] = []
    fin = None
    saltos = 0
    while True:
        largo = datos[pos]
        if largo == 0:
            pos += 1
            break
        if largo & 0xC0 == 0xC0:
            if fin is None:
                fin = pos + 2
            pos = ((largo & 0x3F) << 8) | datos[pos + 1]
            saltos += 1
            if saltos > 20:
                raise ValueError("bucle de compresión DNS")
            continue
        etiquetas.append(datos[pos + 1 : pos + 1 + largo].decode("utf-8", "replace"))
        pos += 1 + largo
    return ".".join(etiquetas), (fin if fin is not None else pos)


def consulta_ptr_mdns(ip: str) -> bytes:
    inverso = ".".join(reversed(ip.split("."))) + ".in-addr.arpa"
    cabecera = struct.pack("!HHHHHH", random.randint(0, 0xFFFF), 0, 1, 0, 0, 0)
    return cabecera + _codificar_nombre_dns(inverso) + struct.pack("!HH", 12, 1)


def parsear_respuesta_ptr(datos: bytes) -> str | None:
    if len(datos) < 12:
        return None
    _, _, qd, an, _, _ = struct.unpack("!HHHHHH", datos[:12])
    pos = 12
    for _ in range(qd):
        _, pos = _leer_nombre_dns(datos, pos)
        pos += 4
    for _ in range(an):
        _, pos = _leer_nombre_dns(datos, pos)
        tipo, _, _, largo = struct.unpack("!HHIH", datos[pos : pos + 10])
        pos += 10
        if tipo == 12:
            nombre, _ = _leer_nombre_dns(datos, pos)
            return nombre.rstrip(".")
        pos += largo
    return None


def nombre_mdns(ip: str, espera: float = 1.0) -> str | None:
    """Pregunta directamente al dispositivo por su nombre Bonjour (p. ej. 'iPhone-de-Luis.local').
    iPhone, iPad, Mac, muchos Android, impresoras y TVs responden."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(espera)
    try:
        s.sendto(consulta_ptr_mdns(ip), (ip, 5353))
        datos, _ = s.recvfrom(4096)
        return parsear_respuesta_ptr(datos)
    except (OSError, ValueError, struct.error, IndexError):
        return None
    finally:
        s.close()


def nombre_netbios(ip: str, espera: float = 1.0) -> str | None:
    """Nombre de equipo Windows/Samba vía NetBIOS (UDP 137)."""
    nombre_cod = b"\x20" + b"CK" + b"AA" * 15 + b"\x00"  # nombre comodín '*'
    paquete = struct.pack("!HHHHHH", random.randint(0, 0xFFFF), 0, 1, 0, 0, 0) + nombre_cod + struct.pack("!HH", 0x21, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(espera)
    try:
        s.sendto(paquete, (ip, 137))
        datos, _ = s.recvfrom(2048)
        return parsear_netbios(datos)
    except OSError:
        return None
    finally:
        s.close()


def parsear_netbios(datos: bytes) -> str | None:
    pos = 56
    if len(datos) <= pos:
        return None
    cantidad = datos[pos]
    pos += 1
    for _ in range(cantidad):
        entrada = datos[pos : pos + 18]
        if len(entrada) < 18:
            break
        nombre = entrada[:15].decode("ascii", "replace").strip()
        sufijo = entrada[15]
        es_grupo = entrada[16] & 0x80
        if sufijo == 0x00 and not es_grupo and nombre:
            return nombre
        pos += 18
    return None


NOMBRE_DNS_INUTIL = re.compile(r"^ip-\d+-\d+-\d+-\d+|docker\.internal$|\.ec2\.internal$|\.compute\.internal$|^localhost", re.I)


def nombre_util(nombre: str | None) -> str | None:
    """Descarta nombres inventados por Docker, VPN o el resolvedor (p. ej. 'ip-192-168-1-5.ec2.internal')."""
    if not nombre or NOMBRE_DNS_INUTIL.search(nombre) or IP_RE.fullmatch(nombre):
        return None
    return nombre


def nombre_dns(ip: str) -> str | None:
    try:
        return nombre_util(socket.gethostbyaddr(ip)[0])
    except OSError:
        return None


# --- Puertos que delatan el tipo de equipo -----------------------------------

PUERTOS = {
    62078: "sincronización Apple (iPhone/iPad)",
    7000: "AirPlay",
    445: "archivos compartidos (Windows/SMB)",
    3389: "escritorio remoto Windows",
    548: "AFP (Mac)",
    22: "SSH",
    9100: "impresión directa",
    631: "IPP (impresora)",
    8009: "Chromecast / Google TV",
    8008: "Chromecast / Google TV",
    554: "RTSP (cámara/DVR)",
    5555: "ADB (Android TV / Fire TV)",
    53: "DNS (router)",
    80: "web",
    443: "web segura",
}


def puertos_abiertos(ip: str, espera: float = 0.6) -> list[int]:
    abiertos = []
    for puerto in PUERTOS:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(espera)
            if s.connect_ex((ip, puerto)) == 0:
                abiertos.append(puerto)
    return abiertos


# --- Clasificación -----------------------------------------------------------

TELEFONO = "Teléfono/tablet"
COMPUTADORA = "Computadora"
TV = "TV / streaming"
IMPRESORA = "Impresora"
ROUTER = "Router / red"
CAMARA = "Cámara"
ALTAVOZ = "Altavoz inteligente"
IOT = "IoT / domótica"
CONSOLA = "Consola"
DESCONOCIDO = "Desconocido"

PATRONES_NOMBRE = [
    (r"iphone|ipad|android|galaxy|\bsm-|pixel|redmi|xiaomi|poco|moto|huawei|honor|oppo|vivo|realme|oneplus|nokia|phone|celular|movil", TELEFONO),
    (r"macbook|imac|mac-?mini|mac-?pro|desktop-|laptop|notebook|-pc\b|\bpc-|thinkpad|surface|ubuntu|fedora|debian", COMPUTADORA),
    (r"\btv\b|-tv|tv-|roku|chromecast|fire-?tv|bravia|webos|tizen|appletv|apple-tv|shield", TV),
    (r"printer|impresora|epson|canon|brother|laserjet|officejet|deskjet|\bhp[a-f0-9]{6}", IMPRESORA),
    (r"echo|alexa|google-?home|nest|sonos|homepod", ALTAVOZ),
    (r"cam\b|camera|camara|ipcam|dvr|nvr|hikvision|dahua|wyze|ring-", CAMARA),
    (r"xbox|playstation|\bps[345]\b|nintendo|switch", CONSOLA),
    (r"router|gateway|modem|\bap\b|access-?point|mesh|deco|eero|orbi", ROUTER),
    (r"esp[-_]|espressif|tasmota|shelly|tuya|sonoff|smart-?plug|bulb", IOT),
]

PATRONES_FABRICANTE = [
    (r"samsung|xiaomi|huawei|honor|oppo|vivo|realme|oneplus|motorola|zte|nokia|guangdong oppo|tcl comm|google", TELEFONO, 2),
    (r"intel|realtek|liteon|lite-on|azurewave|hon hai|foxconn|dell|lenovo|hewlett|asustek|micro-star|gigabyte|acer|chicony|qualcomm atheros|rivet|killer", COMPUTADORA, 2),
    (r"roku|vizio|lg electronics|sony|hisense|tcl king|sharp|philips|amazon technologies", TV, 1),
    (r"seiko epson|canon|brother|lexmark|kyocera|xerox|ricoh", IMPRESORA, 3),
    (r"tp-link|ubiquiti|netgear|arris|technicolor|sagemcom|zyxel|mikrotik|d-link|huawei device|cisco|aruba|eero|commscope|sercomm|askey|mitrastar", ROUTER, 2),
    (r"hikvision|dahua|axis comm|wyze|reolink|ezviz", CAMARA, 3),
    (r"espressif|tuya|shelly|sonoff|itead|signify|lifx", IOT, 3),
    (r"sonos", ALTAVOZ, 3),
    (r"nintendo|sony interactive|microsoft", CONSOLA, 1),
    (r"raspberry", COMPUTADORA, 2),
]

PISTAS_PUERTO = {
    62078: (TELEFONO, 5),
    445: (COMPUTADORA, 2),
    3389: (COMPUTADORA, 3),
    548: (COMPUTADORA, 3),
    22: (COMPUTADORA, 1),
    9100: (IMPRESORA, 4),
    631: (IMPRESORA, 2),
    8009: (TV, 3),
    8008: (TV, 2),
    554: (CAMARA, 3),
    5555: (TV, 2),
    53: (ROUTER, 3),
}


@dataclass
class Dispositivo:
    ip: str
    mac: str | None = None
    fabricante: str | None = None
    nombre: str | None = None
    puertos: list[int] = field(default_factory=list)
    tipo: str = DESCONOCIDO
    razones: list[str] = field(default_factory=list)
    es_este_equipo: bool = False


def clasificar(d: Dispositivo, puerta_enlace: str | None = None) -> None:
    puntos: dict[str, int] = {}
    razones: list[str] = []

    def sumar(tipo: str, peso: int, razon: str) -> None:
        puntos[tipo] = puntos.get(tipo, 0) + peso
        razones.append(razon)

    if d.es_este_equipo:
        sumar(COMPUTADORA, 10, "este equipo")
    if puerta_enlace and d.ip == puerta_enlace:
        sumar(ROUTER, 6, "es la puerta de enlace")

    nombre = (d.nombre or "").lower()
    for patron, tipo in PATRONES_NOMBRE:
        if nombre and re.search(patron, nombre):
            sumar(tipo, 5, f"nombre '{d.nombre}'")
            break

    fab = (d.fabricante or "").lower()
    if "apple" in fab:
        # Apple fabrica iPhone, iPad, Mac, Apple TV...: lo deciden nombre y puertos.
        razones.append("fabricante Apple")
        if not puntos:
            sumar(TELEFONO, 1, "Apple sin más datos: probable iPhone/iPad o Mac")
    else:
        for patron, tipo, peso in PATRONES_FABRICANTE:
            if fab and re.search(patron, fab):
                sumar(tipo, peso, f"fabricante {d.fabricante}")
                break

    if d.mac and mac_aleatoria(d.mac):
        sumar(TELEFONO, 2, "MAC privada/aleatoria (típica de teléfonos y tablets)")

    for p in d.puertos:
        if p in PISTAS_PUERTO:
            tipo, peso = PISTAS_PUERTO[p]
            sumar(tipo, peso, f"puerto {p} ({PUERTOS[p]})")

    if "apple" in fab and 548 in d.puertos and 62078 not in d.puertos:
        sumar(COMPUTADORA, 2, "Apple con AFP: probable Mac")

    d.razones = razones
    d.tipo = max(puntos, key=puntos.get) if puntos else DESCONOCIDO


def puerta_de_enlace() -> str | None:
    """Mejor esfuerzo: lee la ruta por defecto del sistema."""
    try:
        if SISTEMA == "Windows":
            salida = subprocess.run(["route", "print", "-4", "0.0.0.0"], capture_output=True, text=True, errors="replace", timeout=5).stdout
            for linea in salida.splitlines():
                campos = linea.split()
                if len(campos) >= 3 and campos[0] == "0.0.0.0" and campos[1] == "0.0.0.0":
                    return campos[2]
        elif SISTEMA == "Darwin":
            salida = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"gateway:\s*(\S+)", salida)
            return m.group(1) if m else None
        else:
            salida = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5).stdout
            m = re.search(r"default via (\S+)", salida)
            return m.group(1) if m else None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def escanear_red(rango: str | None, actualizar_oui: bool, sin_puertos: bool) -> list[Dispositivo]:
    propia = ip_local()
    red = ipaddress.ip_network(rango or f"{propia}/24", strict=False)
    hosts = [str(h) for h in red.hosts()]
    if len(hosts) > 4096:
        sys.exit("El rango es demasiado grande (más de 4096 direcciones). Usa algo como 192.168.1.0/24.")

    print(f"Tu IP: {propia} · escaneando {red} ({len(hosts)} direcciones)…")
    fabricantes = BaseFabricantes.cargar(actualizar_oui)
    gw = puerta_de_enlace()

    # 1) Barrido: aunque un teléfono no responda al ping, la consulta ARP lo deja en la tabla.
    with cf.ThreadPoolExecutor(max_workers=128) as ex:
        list(ex.map(ping, hosts))
    tabla = {ip: mac for ip, mac in leer_tabla_arp().items() if ipaddress.ip_address(ip) in red}

    dispositivos = {ip: Dispositivo(ip=ip, mac=mac) for ip, mac in tabla.items()}
    dispositivos.setdefault(propia, Dispositivo(ip=propia, es_este_equipo=True)).es_este_equipo = True

    print(f"Encontrados {len(dispositivos)} dispositivos. Identificando (nombres y puertos)…")

    def detallar(d: Dispositivo) -> Dispositivo:
        if d.mac:
            d.fabricante = fabricantes.buscar(d.mac)
        d.nombre = nombre_mdns(d.ip) or nombre_netbios(d.ip) or nombre_dns(d.ip)
        if d.es_este_equipo:
            d.nombre = nombre_util(d.nombre) or socket.gethostname()
        if not sin_puertos and not d.es_este_equipo:
            d.puertos = puertos_abiertos(d.ip)
        clasificar(d, gw)
        return d

    with cf.ThreadPoolExecutor(max_workers=32) as ex:
        resultado = list(ex.map(detallar, dispositivos.values()))
    return sorted(resultado, key=lambda d: ipaddress.ip_address(d.ip))


def imprimir_red(dispositivos: list[Dispositivo], detalle: bool) -> None:
    print()
    print(f"{'IP':<16}{'MAC':<19}{'Tipo':<20}{'Nombre':<28}Fabricante")
    print("-" * 110)
    for d in dispositivos:
        mac = d.mac or "(este equipo)"
        fab = d.fabricante or ("MAC privada" if d.mac and mac_aleatoria(d.mac) else "desconocido")
        print(f"{d.ip:<16}{mac:<19}{d.tipo:<20}{(d.nombre or '-')[:27]:<28}{fab[:30]}")
        if detalle and d.razones:
            print(f"{'':<16}↳ {'; '.join(d.razones)}")
    telefonos = [d for d in dispositivos if d.tipo == TELEFONO]
    print(f"\n{len(dispositivos)} dispositivos · {len(telefonos)} posibles teléfonos/tablets.")
    print("\nResumen:")
    for d in dispositivos:
        if d.es_este_equipo:
            quien = "esta computadora"
        else:
            quien = d.nombre or (f"marca {d.fabricante}" if d.fabricante else "sin nombre, marca oculta (MAC privada)" if d.mac and mac_aleatoria(d.mac) else "sin nombre ni marca")
        print(f"  • {d.ip:<15} {d.tipo:<20} {quien}")
    print("Nota: un teléfono con la pantalla apagada puede tardar en responder; repite el escaneo si falta alguno.")


# ---------------------------------------------------------------------------
# Bluetooth (BLE)
# ---------------------------------------------------------------------------

EMPRESAS_BT = {
    0x004C: "Apple",
    0x0006: "Microsoft",
    0x0075: "Samsung",
    0x00E0: "Google",
    0x0087: "Garmin",
    0x038F: "Xiaomi",
    0x027D: "Huawei",
    0x0171: "Amazon",
    0x0059: "Nordic (genérico)",
    0x02E5: "Espressif",
}

TIPOS_APPLE = {
    0x02: "iBeacon",
    0x05: "AirDrop (iPhone/iPad/Mac)",
    0x07: "AirPods / Beats",
    0x09: "AirPlay",
    0x0C: "Handoff (iPhone/iPad/Mac en uso)",
    0x0F: "Apple (acción cercana)",
    0x10: "iPhone/iPad/Mac/Watch cercano",
    0x12: "Red Encontrar de Apple (AirTag o Apple sin conexión)",
}

TIPOS_MICROSOFT = {1: "Xbox", 6: "iPhone (con app Microsoft)", 7: "iPad", 8: "Android (con app Microsoft)", 9: "PC con Windows"}

SERVICIOS_BT = {
    "0000fe2c": "Google Fast Pair (audífonos/Android)",
    "0000fd5a": "Samsung SmartThings Find",
    "0000feaa": "Eddystone (baliza)",
    "0000180d": "Pulsómetro",
    "0000180f": "Batería (accesorio)",
}

TELEFONO_BT = re.compile(r"iphone|ipad|galaxy|pixel|android|redmi|xiaomi|moto|huawei|oppo|vivo|oneplus|phone", re.I)


def tipos_apple(datos: bytes) -> list[int]:
    """Los datos de fabricante de Apple son una lista TLV: tipo, largo, contenido."""
    tipos = []
    pos = 0
    while pos + 1 < len(datos):
        tipo, largo = datos[pos], datos[pos + 1]
        tipos.append(tipo)
        pos += 2 + largo
    return tipos


def describir_bt(nombre: str | None, fabricante: dict[int, bytes], servicios_datos: dict[str, bytes], uuids: list[str]) -> tuple[str, bool]:
    """Devuelve (descripción, es_probable_telefono)."""
    partes: list[str] = []
    telefono = bool(nombre and TELEFONO_BT.search(nombre))
    for cid, datos in fabricante.items():
        empresa = EMPRESAS_BT.get(cid, f"empresa 0x{cid:04X}")
        if cid == 0x004C:
            tipos = tipos_apple(datos)
            etiquetas = [TIPOS_APPLE[t] for t in tipos if t in TIPOS_APPLE]
            partes.append("Apple: " + ", ".join(etiquetas) if etiquetas else "Apple")
            if any(t in (0x05, 0x0C, 0x10) for t in tipos):
                telefono = True
        elif cid == 0x0006 and len(datos) >= 2:
            tipo = datos[1] & 0x1F
            partes.append("Microsoft: " + TIPOS_MICROSOFT.get(tipo, "dispositivo"))
            telefono = telefono or tipo in (6, 7, 8)
        elif cid in (0x0075, 0x00E0, 0x038F, 0x027D):
            # Estas marcas anuncian desde teléfonos, pero también desde relojes, audífonos y TVs.
            partes.append(f"{empresa} (teléfono, reloj, audífonos o TV)")
            telefono = True
        else:
            partes.append(empresa)
    for uuid in list(servicios_datos) + list(uuids):
        corto = uuid.lower()[:8]
        if corto in SERVICIOS_BT:
            partes.append(SERVICIOS_BT[corto])
    return (" · ".join(dict.fromkeys(partes)) or "sin datos de fabricante"), telefono


def distancia_aprox(rssi: float, tx_1m: int = -59, n: float = 2.5) -> float:
    """Modelo log-distancia. Es orientativo: paredes, bolsillos y cuerpos cambian mucho la señal."""
    return round(10 ** ((tx_1m - rssi) / (10 * n)), 1)


@dataclass
class VistoBT:
    direccion: str
    nombre: str | None
    descripcion: str
    telefono: bool
    rssi: float
    ultimo: float
    veces: int = 1


def _importar_bleak():
    try:
        from bleak import BleakScanner  # noqa: WPS433
    except ImportError:
        sys.exit("Falta la librería 'bleak'. Instálala con:  python -m pip install bleak")
    return BleakScanner


def _actualizar(vistos: dict[str, VistoBT], dispositivo, adv) -> VistoBT:
    nombre = adv.local_name or getattr(dispositivo, "name", None)
    descripcion, telefono = describir_bt(nombre, adv.manufacturer_data, adv.service_data, adv.service_uuids)
    previo = vistos.get(dispositivo.address)
    if previo:
        previo.rssi = 0.7 * previo.rssi + 0.3 * adv.rssi  # suavizado
        previo.ultimo = time.time()
        previo.veces += 1
        previo.nombre = nombre or previo.nombre
        if descripcion != "sin datos de fabricante":
            previo.descripcion, previo.telefono = descripcion, telefono or previo.telefono
        return previo
    visto = VistoBT(dispositivo.address, nombre, descripcion, telefono, float(adv.rssi), time.time())
    vistos[dispositivo.address] = visto
    return visto


async def escanear_bt(segundos: float) -> list[VistoBT]:
    BleakScanner = _importar_bleak()
    vistos: dict[str, VistoBT] = {}
    print(f"Escuchando Bluetooth durante {segundos:.0f} s…")
    async with BleakScanner(lambda d, a: _actualizar(vistos, d, a)):
        await asyncio.sleep(segundos)
    return sorted(vistos.values(), key=lambda v: v.rssi, reverse=True)


def imprimir_bt(vistos: list[VistoBT]) -> None:
    print()
    print(f"{'Señal':<9}{'Dist.~':<8}{'Tel?':<6}{'Dirección':<40}{'Nombre':<24}Qué es")
    print("-" * 120)
    for v in vistos:
        print(f"{v.rssi:>5.0f} dBm{distancia_aprox(v.rssi):>6} m  {'sí' if v.telefono else '':<5}{v.direccion:<40}{(v.nombre or '-')[:23]:<24}{v.descripcion}")
    print(f"\n{len(vistos)} dispositivos Bluetooth. Señal más alta (más cerca de 0) = más cerca.")
    print("Los teléfonos cambian su dirección Bluetooth cada ~15 min por privacidad: para seguir uno usa 'rastrear --buscar'.")


def barra(rssi: float) -> str:
    nivel = max(0, min(20, int((rssi + 100) / 3)))  # -100 dBm = vacío, -40 dBm = lleno
    return "█" * nivel + "░" * (20 - nivel)


async def rastrear(direccion: str | None, buscar: str | None, solo_telefonos: bool) -> None:
    BleakScanner = _importar_bleak()
    vistos: dict[str, VistoBT] = {}
    patron = re.compile(re.escape(buscar), re.I) if buscar else None

    def coincide(v: VistoBT) -> bool:
        if direccion:
            return v.direccion.lower() == direccion.lower()
        if solo_telefonos and not v.telefono:
            return False
        return not patron or bool(patron.search(f"{v.nombre or ''} {v.descripcion}"))

    print("Modo frío/caliente: camina despacio y gira; la señal sube al acercarte. Ctrl+C para salir.")
    print("Consejo: deja tu equipo quieto unos segundos en cada punto; la señal Bluetooth fluctúa mucho.\n")
    anterior = None
    async with BleakScanner(lambda d, a: _actualizar(vistos, d, a)):
        try:
            while True:
                await asyncio.sleep(1)
                ahora = time.time()
                candidatos = [v for v in vistos.values() if ahora - v.ultimo < 6 and coincide(v)]
                if not candidatos:
                    print("\r  … sin señal del objetivo (¿apagado, sin batería o fuera de alcance?)" + " " * 30, end="", flush=True)
                    continue
                objetivo = max(candidatos, key=lambda v: v.rssi)
                tendencia = ""
                if anterior is not None:
                    delta = objetivo.rssi - anterior
                    tendencia = "▲ más caliente" if delta > 1.5 else "▼ más frío" if delta < -1.5 else "= igual"
                anterior = objetivo.rssi
                etiqueta = (objetivo.nombre or objetivo.descripcion)[:32]
                print(
                    f"\r  {barra(objetivo.rssi)} {objetivo.rssi:>5.0f} dBm  ~{distancia_aprox(objetivo.rssi):>5} m  {tendencia:<15} {etiqueta:<32}",
                    end="",
                    flush=True,
                )
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Línea de comandos
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass

    parser = argparse.ArgumentParser(description="Escáner de red local y Bluetooth.")
    sub = parser.add_subparsers(dest="modo")

    p_red = sub.add_parser("red", help="dispositivos conectados a tu red")
    p_red.add_argument("--rango", help="red a escanear, p. ej. 192.168.0.0/24 (por defecto, la tuya /24)")
    p_red.add_argument("--rapido", action="store_true", help="no revisar puertos (más rápido, identifica peor)")
    p_red.add_argument("--actualizar-fabricantes", action="store_true", help="volver a descargar la base de fabricantes")
    p_red.add_argument("--detalle", action="store_true", help="mostrar por qué se clasificó cada dispositivo")

    p_bt = sub.add_parser("bt", help="dispositivos Bluetooth cercanos")
    p_bt.add_argument("--segundos", type=float, default=15)
    p_bt.add_argument("--solo-telefonos", action="store_true")

    p_ra = sub.add_parser("rastrear", help="modo frío/caliente para acercarte a un dispositivo Bluetooth")
    p_ra.add_argument("--direccion", help="dirección exacta mostrada por 'bt'")
    p_ra.add_argument("--buscar", help="texto en el nombre o descripción, p. ej. iphone, galaxy, samsung, apple")
    p_ra.add_argument("--solo-telefonos", action="store_true", help="seguir el teléfono con señal más fuerte")

    args = parser.parse_args(argv)
    modo = args.modo or "todo"

    try:
        if modo in ("red", "todo"):
            dispositivos = escanear_red(
                getattr(args, "rango", None),
                getattr(args, "actualizar_fabricantes", False),
                getattr(args, "rapido", False),
            )
            imprimir_red(dispositivos, getattr(args, "detalle", False))
        if modo in ("bt", "todo"):
            vistos = asyncio.run(escanear_bt(getattr(args, "segundos", 15)))
            if getattr(args, "solo_telefonos", False):
                vistos = [v for v in vistos if v.telefono]
            imprimir_bt(vistos)
        if modo == "rastrear":
            if not (args.direccion or args.buscar or args.solo_telefonos):
                parser.error("indica --direccion, --buscar o --solo-telefonos")
            asyncio.run(rastrear(args.direccion, args.buscar, args.solo_telefonos))
    except KeyboardInterrupt:
        print("\nDetenido.")
    except Exception as error:  # Bluetooth apagado, sin adaptador o sin permiso
        if modo in ("bt", "todo", "rastrear") and (type(error).__name__ == "BleakError" or isinstance(error, OSError)):
            sys.exit(
                f"\nNo se pudo usar Bluetooth: {error}\n"
                "Revisa que esté encendido y que el equipo tenga adaptador. En macOS, da permiso de Bluetooth a la Terminal "
                "(Ajustes > Privacidad y seguridad > Bluetooth); en Linux, que el servicio bluetooth esté activo."
            )
        raise


if __name__ == "__main__":
    main()
