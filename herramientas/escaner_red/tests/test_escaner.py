import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import escaner as e  # noqa: E402


def test_normalizar_y_mac_aleatoria():
    assert e.normalizar_mac("a:b:c:d:e:f") == "0A:0B:0C:0D:0E:0F"
    assert e.normalizar_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert e.mac_aleatoria("DA:A1:19:00:00:01")  # bit "administrada localmente"
    assert not e.mac_aleatoria("3C:22:FB:00:00:01")


def test_parsear_arp_windows_macos_linux():
    windows = """
Interfaz: 192.168.1.10 --- 0x7
  Dirección de Internet  Dirección física      Tipo
  192.168.1.1           a4-2b-b0-11-22-33     dinámico
  192.168.1.23          da-a1-19-44-55-66     dinámico
  192.168.1.255         ff-ff-ff-ff-ff-ff     estático
  224.0.0.22            01-00-5e-00-00-16     estático
"""
    macos = "? (192.168.1.5) at 3c:22:fb:1:2:3 on en0 ifscope [ethernet]\n? (192.168.1.9) at (incomplete) on en0"
    linux = "192.168.1.7 dev wlan0 lladdr b8:27:eb:aa:bb:cc REACHABLE\n192.168.1.8 dev wlan0 FAILED"
    assert e.parsear_tabla_arp(windows) == {"192.168.1.1": "A4:2B:B0:11:22:33", "192.168.1.23": "DA:A1:19:44:55:66"}
    assert e.parsear_tabla_arp(macos) == {"192.168.1.5": "3C:22:FB:01:02:03"}
    assert e.parsear_tabla_arp(linux) == {"192.168.1.7": "B8:27:EB:AA:BB:CC"}


def test_base_fabricantes_prefijo_mas_largo():
    manuf = "# comentario\n3C:22:FB\tApple\tApple, Inc.\n70:B3:D5\tIEEERegi\tIEEE Registration Authority\n70:B3:D5:12:30:00/36\tCorta\tEmpresa Pequeña\n"
    base = e.BaseFabricantes(e.parsear_manuf(manuf))
    assert base.buscar("3c:22:fb:00:00:01") == "Apple, Inc."
    assert base.buscar("70:B3:D5:12:3F:FF") == "Empresa Pequeña"
    assert base.buscar("70:B3:D5:99:00:00") == "IEEE Registration Authority"
    assert base.buscar("00:00:01:00:00:00") is None


def test_parsear_ieee_csv():
    texto = 'Registry,Assignment,Organization Name,Organization Address\nMA-L,3C22FB,"Apple, Inc.",Cupertino\n'
    assert e.parsear_ieee_csv(texto) == {(24, "3C22FB"): "Apple, Inc."}


def _respuesta_ptr(ip, nombre):
    consulta = e.consulta_ptr_mdns(ip)
    cabecera = struct.pack("!HHHHHH", 0, 0x8400, 1, 1, 0, 0)
    pregunta = consulta[12:]
    respuesta = b"\xc0\x0c" + struct.pack("!HHIH", 12, 1, 120, 0)
    rdata = e._codificar_nombre_dns(nombre)
    respuesta = respuesta[:-2] + struct.pack("!H", len(rdata)) + rdata
    return cabecera + pregunta + respuesta


def test_parsear_respuesta_mdns():
    datos = _respuesta_ptr("192.168.1.23", "iPhone-de-Luis.local")
    assert e.parsear_respuesta_ptr(datos) == "iPhone-de-Luis.local"
    assert e.parsear_respuesta_ptr(b"corto") is None


def test_parsear_netbios():
    cabecera = b"\x00" * 56
    entrada_grupo = b"WORKGROUP".ljust(15) + b"\x00" + b"\x84\x00"
    entrada_equipo = b"DESKTOP-ABC".ljust(15) + b"\x00" + b"\x04\x00"
    datos = cabecera + bytes([2]) + entrada_grupo + entrada_equipo
    assert e.parsear_netbios(datos) == "DESKTOP-ABC"


def test_clasificar():
    iphone = e.Dispositivo(ip="192.168.1.23", mac="DA:A1:19:44:55:66", puertos=[62078])
    e.clasificar(iphone)
    assert iphone.tipo == e.TELEFONO

    pc = e.Dispositivo(ip="192.168.1.30", mac="00:1B:21:00:00:01", fabricante="Intel Corporate", nombre="DESKTOP-ABC", puertos=[445, 3389])
    e.clasificar(pc)
    assert pc.tipo == e.COMPUTADORA

    router = e.Dispositivo(ip="192.168.1.1", mac="A4:2B:B0:11:22:33", fabricante="TP-LINK TECHNOLOGIES", puertos=[53, 80])
    e.clasificar(router, "192.168.1.1")
    assert router.tipo == e.ROUTER

    impresora = e.Dispositivo(ip="192.168.1.40", mac="00:26:AB:00:00:01", fabricante="Seiko Epson Corporation", puertos=[9100, 631])
    e.clasificar(impresora)
    assert impresora.tipo == e.IMPRESORA

    mac = e.Dispositivo(ip="192.168.1.50", mac="3C:22:FB:00:00:01", fabricante="Apple, Inc.", nombre="MacBook-Air.local", puertos=[22, 445])
    e.clasificar(mac)
    assert mac.tipo == e.COMPUTADORA

    nada = e.Dispositivo(ip="192.168.1.60", mac="00:00:01:00:00:01")
    e.clasificar(nada)
    assert nada.tipo == e.DESCONOCIDO


def test_describir_bt():
    desc, tel = e.describir_bt(None, {0x004C: bytes([0x10, 0x05, 1, 2, 3, 4, 5])}, {}, [])
    assert tel and "iPhone/iPad/Mac/Watch" in desc

    desc, tel = e.describir_bt(None, {0x004C: bytes([0x07, 0x02, 0, 0])}, {}, [])
    assert not tel and "AirPods" in desc

    desc, tel = e.describir_bt("Galaxy S24", {}, {}, [])
    assert tel

    desc, tel = e.describir_bt(None, {0x0006: bytes([0x01, 0x09, 0x20])}, {}, [])
    assert "PC con Windows" in desc and not tel

    desc, tel = e.describir_bt(None, {}, {"0000fe2c-0000-1000-8000-00805f9b34fb": b""}, [])
    assert "Fast Pair" in desc


def test_distancia_y_barra():
    assert e.distancia_aprox(-59) == 1.0
    assert e.distancia_aprox(-84) == 10.0
    assert e.barra(-40) == "█" * 20
    assert e.barra(-120) == "░" * 20


def test_cli_sin_objetivo_falla():
    import pytest

    with pytest.raises(SystemExit):
        e.main(["rastrear"])


def test_parsear_nmap_y_busqueda():
    texto = "# comentario\n4448B9 MitraStar Technology\n2418C6 Hunan FN-Link Technology Limited\n94652D OnePlus Technology (Shenzhen)\n70B3D5123 Empresa Pequeña\n"
    base = e.BaseFabricantes(e.parsear_nmap(texto))
    assert base.buscar("44:48:B9:4C:1E:18") == "MitraStar Technology"
    assert base.buscar("94:65:2d:00:00:01") == "OnePlus Technology (Shenzhen)"
    assert base.buscar("70:B3:D5:12:3F:FF") == "Empresa Pequeña"


def test_nombre_util_descarta_nombres_inventados():
    assert e.nombre_util("ip-192-168-1-84.ec2.internal") is None
    assert e.nombre_util("host.docker.internal") is None
    assert e.nombre_util("192.168.1.5") is None
    assert e.nombre_util("Luiss-Mac-mini.local") == "Luiss-Mac-mini.local"
