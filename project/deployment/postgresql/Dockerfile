FROM local/happynewmah-postgresql:18.6
COPY entrypoint.sh /usr/local/bin/tenant-postgresql
RUN chmod 0755 /usr/local/bin/tenant-postgresql
USER 999:10000
ENTRYPOINT ["/usr/local/bin/tenant-postgresql"]
CMD []
