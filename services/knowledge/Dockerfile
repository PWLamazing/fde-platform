ARG P7_BASE_IMAGE=fde-control-preview:20261031-generic
FROM ${P7_BASE_IMAGE}
USER 0:0
WORKDIR /app
COPY --chmod=0444 __init__.py api.py gitlab.py operator.py service.py /app/p7_knowledge/
RUN chmod 0755 /app/p7_knowledge && install -d -m 0700 -o 10002 -g 10002 /var/lib/fde-p7 && install -m 0600 -o 10002 -g 10002 /dev/null /var/lib/fde-p7/.volume
USER 10002:10002
ENTRYPOINT ["python", "-m", "p7_knowledge.api", "--container-loopback", "--config", "/etc/fde-p7/config.json"]
CMD []
