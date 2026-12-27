FROM python:3.13-slim

RUN pip install --no-cache-dir "aiohttp>=3.9,<4" \
    && useradd --system --uid 990 --no-create-home bridge \
    && install -d -o bridge -g bridge /data

COPY evcc_huawei_scharger_ocpp_bridge.py /app/

USER bridge
VOLUME /data
EXPOSE 8890 8891
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8891/', timeout=4)"]

ENTRYPOINT ["python", "-u", "/app/evcc_huawei_scharger_ocpp_bridge.py", \
            "-c", "/config/bridge.conf", "-s", "/data/state.json", "--api-host", "0.0.0.0"]
