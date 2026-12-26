# The two halves of the browser tests: see scripts/browser-tests.sh. The build context is
# tests/, which the service image leaves out.
ARG API_IMAGE=git.gjessing.io/gjessing1/audioreap/api:latest

# The service as it was built, serving sample data instead of a library.
FROM ${API_IMAGE} AS server
RUN pip install --no-cache-dir --root-user-action=ignore "pytest>=8" "pytest-asyncio>=0.23" "fakeredis[lua]>=2.26"
COPY . /app/tests
CMD ["python", "-m", "uvicorn", "tests.e2e.acquisition_preview:app", "--host", "0.0.0.0", "--port", "8018", "--log-level", "warning"]

FROM mcr.microsoft.com/playwright:v1.61.1-noble AS browser
WORKDIR /work
RUN npm init -y >/dev/null && npm install --no-audit --no-fund playwright-core@1.61.1 axe-core@4.14.1
COPY e2e/*.js ./
