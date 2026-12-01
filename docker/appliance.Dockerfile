FROM docker:27-cli AS client
FROM python:3.11-slim
WORKDIR /app
COPY --from=client /usr/local/bin/docker /usr/local/bin/docker
COPY pyproject.toml ./
COPY src ./src
ARG INSTALL_AI_EXTRAS=0
RUN install_target=.; if [ "$INSTALL_AI_EXTRAS" = "1" ]; then install_target='.[ai]'; fi; \
    pip install --no-cache-dir "$install_target" && groupadd -g 10001 appliance && useradd -M -u 10001 -g appliance appliance \
    && mkdir -p /app/data /app/packages && chown appliance:appliance /app/data
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "lilies.api:appliance_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
