FROM python:3.12-alpine

WORKDIR /app
COPY linkding.py youtube_api.py notify.py sync.py auth.py ./

RUN mkdir -p /data /secrets

# State file lives on the mounted data volume; credentials on a read-only
# secrets mount so a compromised job cannot rewrite its own token.
ENV WATCHLATER_STATE_FILE=/data/watchlater-state.json
ENV WATCHLATER_RETRY_CEILING=3
ENV WATCHLATER_MAX_PER_RUN=25

ENTRYPOINT ["python3", "/app/sync.py"]
