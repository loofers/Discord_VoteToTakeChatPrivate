FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY admin.py bot.py mover.py ./
USER 65532:65532
CMD ["python", "-u", "bot.py"]
