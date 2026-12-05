#!/bin/bash

echo "=== EasyPrinter fnOS Starting ==="
echo "Date: $(date)"

echo "Configuring apt sources for faster download..."
cat > /etc/apt/sources.list <<'APTSOURCES'
deb http://mirrors.aliyun.com/debian/ bookworm main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian/ bookworm-updates main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian-security bookworm-security main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian/ bookworm-backports main contrib non-free non-free-firmware
APTSOURCES
printf '%s\n' 'Acquire::Retries "2";' 'Acquire::http::Timeout "20";' 'Acquire::https::Timeout "20";' 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99-easyprinter-network
echo "  Using Aliyun mirror for apt (China mainland optimized)"

mkdir -p /data/uploads /data/db /data/drivers /var/run/dbus /var/run/cups /var/spool/cups/tmp /var/log/cups /var/cache/cups /var/run/avahi-daemon /etc/avahi/services
mkdir -p /data/cloud /data/libreoffice-profile /data/libreoffice-home /usr/share/fonts/easyprinter
chmod 755 /usr/share/fonts/easyprinter 2>/dev/null || true
chmod 1777 /var/spool/cups/tmp 2>/dev/null || true
chmod 755 /var/run/cups /var/log/cups /var/cache/cups 2>/dev/null || true

echo "Setting up USB device permissions..."
if [ -d /dev/bus/usb ]; then
    chmod -R a+rw /dev/bus/usb 2>/dev/null || true
    echo "  /dev/bus/usb permissions set"
fi

echo "Checking document conversion environment..."
if command -v fc-cache >/dev/null 2>&1; then
    fc-cache -f >/dev/null 2>&1 || true
fi
for font_name in "Microsoft YaHei" "SimSun" "FangSong" "KaiTi" "DengXian" "Calibri" "Cambria" "Noto Sans CJK SC"; do
    if command -v fc-match >/dev/null 2>&1; then
        echo "  Font ${font_name}: $(fc-match -f '%{family} | %{file}' "${font_name}" 2>/dev/null | head -c 220)"
    fi
done
echo "Checking LibreOffice high-fidelity engine..."
if command -v soffice >/dev/null 2>&1; then
    echo "  LibreOffice found: $(soffice --version 2>&1 | head -1)"
elif command -v libreoffice >/dev/null 2>&1; then
    echo "  LibreOffice found: $(libreoffice --version 2>&1 | head -1)"
else
    echo "  WARNING: LibreOffice NOT found - Word/Excel/PPT will print blank!"
fi

echo "Stopping ALL existing CUPS processes..."
pkill -9 -x cupsd 2>/dev/null || true
sleep 1
pkill -9 -x cupsd 2>/dev/null || true
sleep 1
rm -f /var/run/cups/cupsd.pid /var/run/cups/cups.sock /var/run/cups/cupsd.port 2>/dev/null || true

echo "Writing CUPS configuration..."
mkdir -p /etc/cups/ppd /etc/cups/ssl /etc/cups/interfaces

# cups-files.conf (User/Group/SystemGroup MUST be here, NOT in cupsd.conf)
cat > /etc/cups/cups-files.conf <<'FILESCONF'
FileDevice Yes
AccessLog /var/log/cups/access_log
ErrorLog /var/log/cups/error_log
PageLog /var/log/cups/page_log
FILESCONF

# cupsd.conf - minimal, known-working config for CUPS 2.4 (Debian Bookworm)
cat > /etc/cups/cupsd.conf <<'CUPSCONF'
LogLevel warn
MaxLogSize 0
Listen 0.0.0.0:631
Listen /var/run/cups/cups.sock
Browsing On
BrowseLocalProtocols dnssd
DefaultAuthType None
DefaultEncryption Never
WebInterface Yes
PreserveJobHistory Yes
PreserveJobFiles No
ServerAlias *
ServerName EasyPrinter
Timeout 60
KeepAlive On
<Location />
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /admin>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /admin/conf>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /printers>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /printers/>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /jobs>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Location /jobs/>
  AuthType None
  Order allow,deny
  Allow all
</Location>
<Policy default>
  JobPrivateAccess all
  JobPrivateValues all
  SubscriptionPrivateAccess all
  SubscriptionPrivateValues all
  <Limit Create-Job Print-Job Print-URI Send-Document Send-URI Validate-Job Get-Jobs Get-Job-Attributes Get-Printer-Attributes CUPS-Get-PPD CUPS-Get-Document Cancel-Job Cancel-Jobs Cancel-My-Jobs Close-Job Hold-Job Release-Job Restart-Job Purge-Jobs Set-Job-Attributes Enable-Printer Disable-Printer Pause-Printer Resume-Printer Set-Printer-Attributes Get-Printers Hold-New-Jobs Release-Held-New-Jobs>
    AuthType None
    Order deny,allow
    Allow all
  </Limit>
  <Limit All>
    AuthType None
    Order deny,allow
    Allow all
  </Limit>
</Policy>
CUPSCONF

touch /etc/cups/printers.conf /etc/cups/classes.conf /etc/cups/printers.conf.O /etc/cups/subscriptions.conf 2>/dev/null || true

# Generate self-signed cert for IPPS (so iOS TLS handshake won't timeout)
mkdir -p /etc/cups/ssl
if [ ! -f /etc/cups/ssl/server.crt ] || [ ! -f /etc/cups/ssl/server.key ]; then
    echo "Generating self-signed certificate for IPPS..."
    IP_ADDR=$(hostname -I 2>/dev/null | awk '{print $1}')
    openssl req -new -x509 -keyout /etc/cups/ssl/server.key -out /etc/cups/ssl/server.crt \
        -days 3650 -nodes -subj "/CN=EasyPrinter/O=EasyPrinter" \
        -addext "subjectAltName=IP:${IP_ADDR:-127.0.0.1},DNS:EasyPrinter,DNS:EasyPrinter.local" \
        2>/dev/null || echo "  cert generation warning"
    chmod 600 /etc/cups/ssl/server.key 2>/dev/null || true
    chmod 644 /etc/cups/ssl/server.crt 2>/dev/null || true
fi

chown -R root:lp /etc/cups /var/spool/cups /var/log/cups /var/cache/cups 2>/dev/null || true
chmod 755 /etc/cups/ppd /etc/cups/ssl 2>/dev/null || true
find /etc/cups/ppd /usr/share/cups/model /usr/share/ppd -name "*.ppd" -exec chmod 644 {} \; -exec chown root:lp {} \; 2>/dev/null || true
echo "  cupsd.conf written"

echo "Testing CUPS configuration..."
cupsd -t 2>&1 || echo "  WARNING: cupsd config test failed"

echo "Starting D-Bus system bus..."
mkdir -p /var/run/dbus
if [ -S /var/run/dbus/system_bus_socket ]; then
    echo "  Host D-Bus socket exists, reusing"
else
    dbus-uuidgen --ensure 2>/dev/null || true
    dbus-daemon --system --fork 2>>/var/log/cups/cupsd-start.log || echo "  dbus-daemon warning"
    sleep 1
fi

echo "Initializing CUPS state directories..."
mkdir -p /var/spool/cups /var/spool/cups/tmp /var/cache/cups /var/log/cups /etc/cups/ppd /etc/cups/ssl
chmod 1777 /var/spool/cups/tmp 2>/dev/null || true
chown -R root:lp /etc/cups /var/spool/cups /var/log/cups /var/cache/cups 2>/dev/null || true
chmod 755 /etc/cups/ppd /etc/cups/ssl 2>/dev/null || true
find /etc/cups/ppd -name "*.ppd" -exec chmod 644 {} \; -exec chown root:lp {} \; 2>/dev/null || true
[ -f /etc/cups/classes.conf ] || echo "" > /etc/cups/classes.conf
[ -f /etc/cups/printers.conf ] || echo "" > /etc/cups/printers.conf

echo "Starting Avahi daemon..."
if pgrep -x avahi-daemon >/dev/null 2>&1; then
    echo "  Avahi daemon already running"
else
    rm -f /var/run/avahi-daemon/pid /run/avahi-daemon/pid 2>/dev/null
    mkdir -p /etc/avahi
    cat > /etc/avahi/avahi-daemon.conf <<'AVAHICONF'
[server]
host-name=EasyPrinter
domain-name=local
use-ipv4=yes
use-ipv6=no
enable-dbus=no
disallow-other-stacks=no
[publish]
disable-publishing=no
publish-addresses=yes
publish-hinfo=yes
publish-workstation=yes
publish-domain=yes
[reflector]
enable-reflector=no
[rlimits]
rlimit-core=0
rlimit-data=4194304
rlimit-fsize=0
rlimit-nofile=768
rlimit-stack=4194304
rlimit-nproc=32
AVAHICONF
    avahi-daemon -D --no-drop-root --no-chroot 2>>/var/log/cups/cupsd-start.log || echo "  avahi start warning"
    sleep 2
    if pgrep -x avahi-daemon >/dev/null 2>&1; then
        echo "  Avahi daemon started successfully"
    else
        echo "  Avahi daemon failed to start"
    fi
fi

echo "Starting IPP-over-USB driverless bridge..."
mkdir -p /var/log/ipp-usb /var/ipp-usb/lock /var/ipp-usb/dev
if command -v ipp-usb >/dev/null 2>&1; then
    if ! pgrep -x ipp-usb >/dev/null 2>&1; then
        ipp-usb standalone -bg -path-log-dir /var/log/ipp-usb \
            -path-lock-file /var/ipp-usb/lock/ipp-usb.lock \
            -path-dev-state-dir /var/ipp-usb/dev \
            >/var/log/ipp-usb/console.log 2>&1 || true
    fi
    ipp-usb check >/dev/null 2>&1 || echo "  No IPP-over-USB device detected; traditional USB backend remains available"
else
    echo "  ipp-usb is not installed; USB fallback drivers remain available"
fi

echo "Starting CUPS..."
export CUPS_DISABLE_COLORMD=1
export COLORD_DISABLE=1
cupsd -f >/var/log/cups/cupsd.log 2>&1 &
CUPS_PID=$!
echo "  cupsd started with PID $CUPS_PID"

# CUPS 2.4 readiness must be based on the daemon process + Unix socket +
# HTTP endpoint. lpstat -r is not a reliable readiness probe on every locale
# and cupsctl can trigger a config reload while the Python app is starting.
CUPS_OK=0
for i in $(seq 1 20); do
    if ! kill -0 "$CUPS_PID" 2>/dev/null; then
        echo "  cupsd PID $CUPS_PID exited unexpectedly"
        tail -50 /var/log/cups/cupsd.log 2>/dev/null || true
        tail -50 /var/log/cups/error_log 2>/dev/null || true
        exit 1
    fi
    if [ -S /var/run/cups/cups.sock ] && curl -fsS --max-time 2 http://127.0.0.1:631/ >/dev/null 2>&1; then
        CUPS_OK=1
        echo "  CUPS is ready after ${i} attempts"
        break
    fi
    echo "  Waiting for CUPS... attempt $i"
    sleep 1
done

if [ "$CUPS_OK" != "1" ]; then
    echo "  ERROR: CUPS failed readiness checks"
    echo "  === cupsd.log ==="
    tail -60 /var/log/cups/cupsd.log 2>/dev/null || true
    echo "  === error_log ==="
    tail -60 /var/log/cups/error_log 2>/dev/null || true
    exit 1
fi

# Sharing/authentication is already declared in cupsd.conf. Do not call cupsctl
# here: it rewrites/reloads CUPS configuration and caused a startup race in 1.6.0.
echo "  CUPS sharing is configured by cupsd.conf"

echo "Checking CUPS status:"
if curl -fsS --max-time 2 http://127.0.0.1:631/ >/dev/null 2>&1; then
    echo "  CUPS HTTP endpoint: OK"
else
    echo "  CUPS HTTP endpoint: FAILED"
fi
lpstat -v 2>/dev/null | head -20 || true

(
    while true; do
        sleep 60
        if [ -d /dev/bus/usb ]; then
            chmod -R a+rw /dev/bus/usb 2>/dev/null || true
        fi
    done
) &

find /data/uploads -type f -mtime +1 -delete 2>/dev/null || true

echo ""
echo "=== EasyPrinter Web on port ${WEB_PORT:-6310} ==="
echo "=== IPP/AirPrint on port 631 ==="
echo "=== Upload: http://<NAS-IP>:${WEB_PORT:-6310}/upload ==="
echo ""

cd /app
exec python3 -u app.py
