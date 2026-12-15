FROM python:3.12-alpine@sha256:b658b05ce9c4eb97ec6fc19424818a1f31993659c2b505a532f470e83807815d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Non-root. /srv/data is the query log volume. Curated public docs are
# not copied into this image; refresh fetches them from GitHub when no
# local file is mounted at /srv/docs. The data directory is created
# before the chown so the named volume initialises with corpus
# ownership instead of root.
RUN adduser -D -u 10001 corpus \
    && mkdir -p /srv/data \
    && chown -R corpus /srv
USER corpus

EXPOSE 8092
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8092"]
