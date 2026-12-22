FROM python:3.12-slim
WORKDIR /app
COPY server.py /app/server.py
EXPOSE 8899
CMD ["python3", "/app/server.py"]
