ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue';"]

ARG MINGIT_URL=https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/MinGit-2.56.1-64-bit.zip
ARG MINGIT_SHA256=4a92850b6e917da4fd010669b614b55dccf5b0ec333a534cc4be4700dfefdafd
RUN Invoke-WebRequest -Uri $env:MINGIT_URL -OutFile C:\Windows\Temp\mingit.zip; \
    if ((Get-FileHash -Algorithm SHA256 C:\Windows\Temp\mingit.zip).Hash.ToLowerInvariant() -ne $env:MINGIT_SHA256.ToLowerInvariant()) { throw 'MinGit digest mismatch' }; \
    New-Item -ItemType Directory -Force C:\Tools\MinGit | Out-Null; \
    Expand-Archive -LiteralPath C:\Windows\Temp\mingit.zip -DestinationPath C:\Tools\MinGit; \
    Remove-Item -LiteralPath C:\Windows\Temp\mingit.zip -Force

WORKDIR C:/src
COPY . .
RUN if (Test-Path -LiteralPath C:\src\.git) { throw 'Git metadata entered the image build context' }; \
    icacls C:\src /grant '*S-1-5-93-2-2:(OI)(CI)M' | Out-Null; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; \
    python -m venv C:\venv; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

ENV PYTHONDONTWRITEBYTECODE=1
RUN $containerPath = 'C:\venv\Scripts;C:\Tools\MinGit\cmd;C:\Tools\MinGit\bin;C:\Tools\MinGit\usr\bin;' + $env:PATH; setx /M PATH $containerPath | Out-Null; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
RUN C:\venv\Scripts\python.exe -m pip install --upgrade pip; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; \
    C:\venv\Scripts\python.exe -m pip install -e . pytest; \
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

USER ContainerUser
CMD ["python", "-c", "import shutil, sys; assert shutil.which('git'); print(sys.version)"]
