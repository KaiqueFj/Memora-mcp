FROM python:3.12-slim
WORKDIR /app
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-remote.txt
COPY brain/*.py brain/
COPY migrations/*.sql migrations/
USER 65534:65534
CMD ["python", "-m", "brain.remote"]
