FROM python:3.12-slim
WORKDIR /workspace
COPY requirements-lock.txt ./
RUN pip install --no-cache-dir -r requirements-lock.txt
COPY app ./app
COPY web ./web
COPY scripts ./scripts
RUN python scripts/create_demo.py
ENV ETHNOMED_BACKEND=sqlite-baseline
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
