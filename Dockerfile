FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --user-group agent \
    && install -d -o agent -g agent /app/data

USER agent
VOLUME ["/app/data"]
EXPOSE 8080
ENTRYPOINT ["paywall-agent"]
CMD ["serve"]
