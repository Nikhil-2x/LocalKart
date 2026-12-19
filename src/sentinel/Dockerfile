FROM python:3.12-alpine
WORKDIR /app
COPY sentinel.py .
ENV PYTHONUNBUFFERED=1
EXPOSE 8090
USER nobody
ENTRYPOINT ["python", "sentinel.py"]
