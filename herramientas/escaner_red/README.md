# Escáner de red y Bluetooth

Script en Python que muestra qué dispositivos hay en tu red local y cuáles están cerca por Bluetooth, e intenta identificar qué es cada uno: teléfono, computadora, TV, impresora, router, cámara o IoT. Tiene un modo «frío/caliente» para acercarte a un dispositivo Bluetooth, por ejemplo un teléfono perdido.

Funciona en Windows, macOS y Linux con Python 3.9 o posterior. Escanea solo redes propias o en las que tengas autorización.

## Instalación

```bash
python -m pip install -r requirements.txt
```

El escaneo de red solo usa la biblioteca estándar. `bleak` hace falta únicamente para Bluetooth.

## Uso

```bash
python escaner.py red --detalle      # red local, con el motivo de cada clasificación
python escaner.py bt                 # Bluetooth cercano durante 15 s
python escaner.py bt --solo-telefonos
python escaner.py rastrear --buscar iphone      # frío/caliente por texto
python escaner.py rastrear --solo-telefonos     # sigue al teléfono con señal más fuerte
python escaner.py                    # red + Bluetooth
```

Otras opciones: `red --rango 192.168.0.0/24`, `red --rapido` (no revisa puertos) y `red --actualizar-fabricantes`.

## Cómo identifica cada dispositivo

**Red**
- **Fabricante de la tarjeta (OUI):** la primera vez descarga la base de fabricantes de Wireshark (o la de la IEEE) y la guarda 90 días en caché.
- **MAC privada:** si la dirección es aleatoria, casi siempre es un teléfono o una tablet. El fabricante queda oculto.
- **Nombre del equipo:** lo pregunta por Bonjour/mDNS (p. ej. `iPhone-de-Ana.local`), NetBIOS (equipos Windows) y DNS inverso.
- **Puertos delatores:** 62078 (iPhone/iPad), 445 y 3389 (Windows), 548 (Mac), 9100 (impresora), 8009 (Chromecast), 554 (cámara), entre otros.

**Bluetooth**
- Lee los datos de fabricante de los anuncios BLE: Apple (iPhone cercano, AirPods, Handoff, red Encontrar), Microsoft (PC con Windows, Xbox), Samsung, Google, Xiaomi, Huawei y algunos servicios conocidos (Google Fast Pair, Samsung Find).
- La distancia es una aproximación a partir de la señal (RSSI). Paredes, bolsillos y cuerpos la alteran mucho.

## Si buscas un teléfono perdido

1. **Primero usa el servicio oficial:** Encontrar (iCloud.com/find) para iPhone o Encontrar mi dispositivo (google.com/android/find) para Android. Desde ahí puedes hacerlo sonar aunque esté en silencio.
2. `python escaner.py red`: si el teléfono está conectado a tu Wi-Fi, confirma que está en casa. La red no indica dónde está dentro de la casa.
3. `python escaner.py bt --solo-telefonos` y luego `rastrear`. Ejecútalo en una laptop y camina con ella: la señal sube al acercarte.

Limitaciones: un teléfono apagado o sin batería no emite nada. Los teléfonos cambian su dirección Bluetooth cada ~15 minutos, así que `rastrear --buscar` sigue el mejor candidato que coincida en lugar de una dirección fija.

## Pruebas

```bash
python -m pytest tests -q
```
