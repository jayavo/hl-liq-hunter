FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY pyproject.toml ./
COPY liqhunter ./liqhunter
RUN pip install . && useradd -m -u 10001 hunter && mkdir -p /app/data && chown hunter /app/data
USER hunter
# Engine runs headless; attach the dashboard with: docker compose exec liqhunter liqhunter tui
CMD ["liqhunter", "run", "--headless", "-c", "/app/config.toml"]
