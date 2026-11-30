FROM syscc/openlistsync:not-for-use-pyinstaller
COPY requirements.txt requirements-storage.txt ./
COPY dockerfiles/install-storage-wheels.sh ./dockerfiles/
RUN pip install --no-cache-dir -r requirements.txt \
    && sh dockerfiles/install-storage-wheels.sh "$(apk --print-arch)"
