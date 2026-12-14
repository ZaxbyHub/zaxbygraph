ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop';"]
WORKDIR C:/src
COPY . .
ENV PYTHONDONTWRITEBYTECODE=1
RUN python -m pip install --upgrade pip; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; \
    python -m pip install -e . pytest; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
USER ContainerUser
