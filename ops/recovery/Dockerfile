# Dedicated batch image only. No Gate application, scheduler, webhook or bot.
ARG PG_MAJOR=18
FROM postgres:${PG_MAJOR}-trixie
RUN apt-get update && apt-get install -y --no-install-recommends python3-venv ca-certificates \
    && rm -rf /var/lib/apt/lists/* && python3 -m venv /opt/recovery
COPY ops/recovery/requirements.txt /tmp/recovery.txt
RUN /opt/recovery/bin/pip install --no-cache-dir --only-binary=:all: -r /tmp/recovery.txt \
    && install -d -o postgres -g postgres -m 0700 /scratch
WORKDIR /job
COPY ops/recovery/*.py ./
ENV RECOVERY_SCRATCH=/scratch PYTHONDONTWRITEBYTECODE=1
USER postgres
ENTRYPOINT ["env", "-u", "PGDATA", "/opt/recovery/bin/python", "/job/run.py"]
CMD ["backup", "main"]
