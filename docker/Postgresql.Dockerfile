FROM postgres:18-bookworm@sha256:bbf83594798e144bff365a9c191c5d779f181fb3135902064ab8ff11918020fc
# fnOS /data traversal requires supplemental host group, including after gosu.
RUN groupadd -g 1000 hostdata && usermod -aG hostdata postgres
