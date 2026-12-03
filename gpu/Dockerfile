# gpusim exporter as an image: DCGM-style GPU metrics + InfiniBand metrics for the 8 simulated H100 nodes.
# Built, scanned (Trivy), signed (cosign) and given an SBOM by .github/workflows/image.yml.
# The lab cluster still runs it from a ConfigMap (gpu/k8s/exporter.yaml) so it works without registry access;
# this image is how it would ship for real.
FROM python:3.15-alpine
# Dependabot (.github/dependabot.yml) bumps this base image; the scan in CI decides if a bump is urgent.
RUN apk upgrade --no-cache
WORKDIR /app
COPY gpusim.py .
# Non-root, and nothing writable is needed: the fault state is mounted read-only at /state.
USER 65534:65534
ENV GPUSIM_STATE=/state/state.json PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 9400
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:9400/healthz || exit 1
ENTRYPOINT ["python", "/app/gpusim.py", "serve", "--port", "9400"]
