FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apk add --no-cache tzdata && adduser -D -H -u 10001 appuser && mkdir -p /data && chown appuser:appuser /data

COPY generate_rss.py /app/generate_rss.py

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).read()" || exit 1

ENTRYPOINT ["python3", "/app/generate_rss.py"]
CMD ["--serve", "--host", "0.0.0.0", "--port", "8080", "--cache-seconds", "900", "--collections", "snips-terbaru,stockbit-research,unboxing,unboxing-ipo,ai-reports-stockbit"]
