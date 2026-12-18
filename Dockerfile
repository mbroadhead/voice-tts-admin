FROM python:3.13-slim
RUN useradd --uid 10001 --create-home admin && mkdir /data && chown admin /data
WORKDIR /app
COPY pyproject.toml README.md ./
COPY voice_tts_admin ./voice_tts_admin
RUN pip install --no-cache-dir .
USER admin
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data HOST=0.0.0.0 PORT=8800
EXPOSE 8800
CMD ["voice-tts-admin", "serve"]
