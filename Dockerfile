FROM python:3.12-slim

WORKDIR /opt/gitreins
COPY pyproject.toml README.md LICENSE ./
COPY engine/*.py ./engine/
COPY gitreins/*.py ./gitreins/
COPY gitreins/install ./gitreins/install
COPY gitreins_mcp/*.py ./gitreins_mcp/
RUN pip install --no-cache-dir . && openssl version
COPY apps/__init__.py ./apps/__init__.py
COPY apps/github_app/*.py ./apps/github_app/

EXPOSE 8080
CMD ["python", "-m", "apps.github_app"]
