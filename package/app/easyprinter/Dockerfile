FROM docker.m.daocloud.io/library/debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=Asia/Shanghai
ENV LANG=zh_CN.UTF-8
ENV LANGUAGE=zh_CN:zh
ENV LC_ALL=zh_CN.UTF-8
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple
ENV PIP_DEFAULT_TIMEOUT=30
ENV PIP_RETRIES=2

RUN cat > /etc/apt/sources.list <<'EOF'
deb http://mirrors.aliyun.com/debian/ bookworm main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian/ bookworm-updates main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian-security bookworm-security main contrib non-free non-free-firmware
deb http://mirrors.aliyun.com/debian/ bookworm-backports main contrib non-free non-free-firmware
EOF

# Keep common modern printer families explicitly. Do not install the broad
# printer-driver-all metapackage or its recommended legacy driver set.
# OpenCV is installed separately as the headless wheel below. Installing
# Debian's python3-opencv pulls VTK/Qt/Mesa/GDAL/LLVM and other desktop/video
# dependencies that are not used by the NAS image-processing pipeline.
RUN printf '%s\n' 'Acquire::Retries "2";' 'Acquire::http::Timeout "20";' 'Acquire::https::Timeout "20";' 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99-easyprinter-network && \
    apt-get update -o Acquire::Retries=2 && \
    apt-get install -y --no-install-recommends \
    locales python3 python3-pip \
    python3-flask python3-pil python3-qrcode python3-numpy \
    cups cups-client cups-ipp-utils cups-filters-core-drivers cups-common cups-filters \
    ipp-usb \
    foomatic-db foomatic-db-engine openprinting-ppds \
    printer-driver-gutenprint printer-driver-hpcups hplip hp-ppd \
    printer-driver-brlaser printer-driver-escpr printer-driver-splix \
    fonts-noto-cjk fonts-wqy-zenhei fonts-wqy-microhei \
    fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea fonts-arphic-ukai fonts-arphic-uming \
    fonts-dejavu-core fonts-opensymbol fonts-urw-base35 \
    avahi-daemon avahi-utils libnss-mdns dbus fontconfig snmp usbutils \
    ghostscript gsfonts poppler-utils libgxps-utils \
    procps curl wget ca-certificates openssl \
    && echo 'zh_CN.UTF-8 UTF-8' > /etc/locale.gen \
    && locale-gen zh_CN.UTF-8 \
    && apt-get install -y --no-install-recommends -t bookworm-backports \
         libreoffice-nogui libreoffice-l10n-zh-cn python3-uno \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/*

# Fontconfig compatibility aliases for common Windows/Office families.
# Use <accept> to bridge Chinese/English family names exposed by the same
# Windows font and <default> only as a last-resort fallback.  This keeps an
# exact uploaded family eligible for selection while still allowing documents
# to render when that proprietary font is genuinely absent.
RUN cat > /etc/fonts/conf.d/99-easyprinter-office-fonts.conf <<'EOF'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <alias><family>Microsoft YaHei</family><accept><family>微软雅黑</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>Microsoft YaHei UI</family><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>微软雅黑</family><accept><family>Microsoft YaHei</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>DengXian</family><accept><family>等线</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>等线</family><accept><family>DengXian</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>SimHei</family><accept><family>黑体</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>黑体</family><accept><family>SimHei</family></accept><default><family>Noto Sans CJK SC</family></default></alias>
  <alias><family>SimSun</family><accept><family>宋体</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>宋体</family><accept><family>SimSun</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>NSimSun</family><accept><family>新宋体</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>新宋体</family><accept><family>NSimSun</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>FangSong</family><accept><family>仿宋</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>仿宋</family><accept><family>FangSong</family></accept><default><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>KaiTi</family><accept><family>楷体</family></accept><default><family>AR PL UKai CN</family><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>楷体</family><accept><family>KaiTi</family></accept><default><family>AR PL UKai CN</family><family>Noto Serif CJK SC</family></default></alias>
  <alias><family>Calibri</family><default><family>Carlito</family></default></alias>
  <alias><family>Cambria</family><default><family>Caladea</family></default></alias>
  <alias><family>Arial</family><default><family>Liberation Sans</family></default></alias>
  <alias><family>Times New Roman</family><default><family>Liberation Serif</family></default></alias>
  <alias><family>Aptos</family><default><family>Carlito</family></default></alias>
  <alias><family>Aptos Display</family><default><family>Carlito</family></default></alias>
</fontconfig>
EOF

# Pin the headless wheel so repeated releases do not silently change the image
# processing ABI. Debian's python3-numpy is deliberately retained and satisfies
# this OpenCV release without pulling another NumPy copy into /usr/local.
RUN pip3 install --no-cache-dir --break-system-packages --prefer-binary --timeout 30 --retries 2 \
    opencv-python-headless==4.10.0.84 \
    pypdf waitress requests && \
    python3 -c "import cv2, numpy as np; assert cv2.__version__.startswith('4.10.0'); img=np.full((64,64,3),180,dtype=np.uint8); gray=cv2.cvtColor(img,cv2.COLOR_BGR2GRAY); clahe=cv2.createCLAHE(clipLimit=2.0,tileGridSize=(8,8)).apply(gray); _,binary=cv2.threshold(clahe,0,255,cv2.THRESH_BINARY+cv2.THRESH_OTSU); src=np.float32([[0,0],[63,0],[63,63],[0,63]]); dst=np.float32([[2,1],[61,2],[62,61],[1,62]]); matrix=cv2.getPerspectiveTransform(src,dst); warped=cv2.warpPerspective(img,matrix,(64,64)); assert binary.shape==(64,64) and warped.shape==(64,64,3); print('OpenCV headless smoke test:',cv2.__version__)"

RUN ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime && \
    echo "Asia/Shanghai" > /etc/timezone && \
    mkdir -p /app /data/uploads /data/db /data/drivers /data/cloud /data/security /data/libreoffice-profile /data/libreoffice-home \
             /usr/share/fonts/easyprinter /var/run/cups /var/spool/cups/tmp && \
    chmod 700 /data/cloud /data/security && \
    fc-cache -f && chmod 1777 /var/spool/cups/tmp

WORKDIR /app
COPY app/ /app/
COPY security/cupsd.conf /app/security/cupsd.conf
COPY security/cups-files.conf /app/security/cups-files.conf
COPY scripts/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && \
    sed -i 's#exec python3 -u app.py#exec python3 -u runtime_entry.py#' /entrypoint.sh && \
    sed -i '/find \/data\/uploads -type f -mtime +1 -delete/d' /entrypoint.sh && \
    sed -i '/^touch \/etc\/cups\/printers.conf/i install -m 0644 /app/security/cupsd.conf /etc/cups/cupsd.conf\ninstall -m 0644 /app/security/cups-files.conf /etc/cups/cups-files.conf' /entrypoint.sh && \
    python3 -m compileall -q /app && \
    bash -n /entrypoint.sh && \
    command -v xpstopdf >/dev/null

# The image build version is the sole source for the version reported by the
# running application.  Require it explicitly so a custom build cannot silently
# inherit an outdated release literal.
ARG RELEASE_VERSION
RUN test -n "$RELEASE_VERSION"
ENV EASYPRINTER_VERSION=${RELEASE_VERSION}
LABEL org.opencontainers.image.version=${RELEASE_VERSION}

EXPOSE 6310 631

# Keep the image's default health contract identical to the fnOS Compose path:
# Web may listen before CUPS, but the image is healthy only after the complete
# EasyPrinter print stack is ready on the dynamically selected external IPP port.
# The Virtual Client static Avahi service file is only one compatibility
# discovery path; the native mDNS responder can remain healthy without it, so
# loss of that file alone must not mark the entire appliance unhealthy.
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=20s \
    CMD PORT="$(cat /data/runtime/cups-port 2>/dev/null || true)"; \
        test -n "$PORT" && [ "$PORT" -gt 0 ] && \
        curl -fsS --max-time 3 http://127.0.0.1:6310/api/health >/dev/null && \
        curl -fsS --max-time 3 http://127.0.0.1:6310/api/virtual-client/info >/dev/null && \
        curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/" >/dev/null && \
        pgrep -x avahi-daemon >/dev/null || exit 1

ENTRYPOINT ["python3", "-u", "/app/fast_entrypoint.py"]
