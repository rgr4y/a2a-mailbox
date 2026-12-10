FROM python:3.13-slim-trixie
WORKDIR /app
ARG A2A_BUILD=dev
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 A2A_BUILD=$A2A_BUILD
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY a2a/ ./a2a/
COPY contract/v1/schema.json ./contract/v1/schema.json
CMD ["sh", "-ec", "umask 077; python -m a2a.ops init; exec gunicorn --bind 0.0.0.0:8091 --workers 1 --threads \"${A2A_THREADS:-64}\" --timeout 15 --no-sendfile a2a.service:app"]
