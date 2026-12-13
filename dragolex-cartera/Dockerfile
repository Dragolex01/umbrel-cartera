FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.115.* "uvicorn[standard]==0.32.*"

COPY app.py portfolio.py ./
COPY static ./static
RUN mkdir -p /app/data

ENV PORT=5099 PRICE_TTL=300 PYTHONUNBUFFERED=1
EXPOSE 5099

CMD ["python3", "app.py"]
