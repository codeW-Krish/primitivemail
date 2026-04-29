FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      postfix \
      postfix-pcre \
      rsyslog \
      gettext-base \
      ca-certificates \
      curl \
      python3 \
      python3-pip \
      python3-dev \
      build-essential \
      libmilter-dev \
      iproute2 && \
    pip3 install --no-cache-dir python-logging-loki pymilter prometheus_client 'pyspf>=2.0,<3' 'dnspython>=2.7,<3' 'dkimpy>=1.1,<2' 'tldextract>=5.0,<6' 'boto3>=1.35,<2' 'urllib3>=2.0,<3' && \
    rm -rf /var/lib/apt/lists/*

# Optional: Datadog APM tracing (enabled via DATADOG_TRACING_ENABLED=true at runtime)
ARG INSTALL_DDTRACE=false
RUN if [ "$INSTALL_DDTRACE" = "true" ]; then \
      pip3 install --no-cache-dir ddtrace; \
    fi

# Optional: OpenTelemetry tracing (enabled via OTEL_TRACING_ENABLED=true at runtime).
# Parallel to ddtrace — deployer picks one at runtime; both can be installed.
#
# Auto-instrumentation packages match the libraries primitivemail uses
# so the OTel path produces the same span graph ddtrace's
# auto-instrumentation does for those libraries:
#   urllib3  — outbound HTTP (webhook + HTTP-style storage uploads)
#   botocore — boto3 (S3 native uploads)
#   logging  — adds otelTraceID/otelSpanID to LogRecord for log-trace
#              correlation
# The opentelemetry-distro package supplies the `opentelemetry-instrument`
# CLI wrapper used by entrypoint.sh to activate everything at startup.
#
# Note: there's no upstream OTel auto-instrumentation for `dnspython`,
# so DNS lookups during SPF/DKIM/DMARC checks don't get their own
# spans. The manual milter.process_email parent span still wraps them
# — we lose per-call breakdown, not trace context.
#
# Auto-instrumentations can be disabled per-library via
# OTEL_PYTHON_DISABLED_INSTRUMENTATIONS=urllib3,botocore,logging if a
# deployer wants only the manual spans.
ARG INSTALL_OTEL=false
RUN if [ "$INSTALL_OTEL" = "true" ]; then \
      pip3 install --no-cache-dir \
        'opentelemetry-api>=1.27,<2' \
        'opentelemetry-sdk>=1.27,<2' \
        'opentelemetry-exporter-otlp-proto-http>=1.27,<2' \
        'opentelemetry-distro>=0.48b0,<1' \
        'opentelemetry-instrumentation-urllib3>=0.48b0,<1' \
        'opentelemetry-instrumentation-botocore>=0.48b0,<1' \
        'opentelemetry-instrumentation-logging>=0.48b0,<1'; \
    fi

# Work dir for our scripts/config
RUN mkdir -p /opt/mx-box /mail/incoming && \
    chmod 750 /mail/incoming
WORKDIR /opt/mx-box

# Copy config + scripts
COPY postfix/postfix-main.cf.template /opt/mx-box/postfix-main.cf.template
COPY postfix/postfix-master.cf.append /opt/mx-box/postfix-master.cf.append
COPY postfix/relay_domains /opt/mx-box/relay_domains
COPY postfix/relay_recipients /opt/mx-box/relay_recipients
COPY postfix/command_filter.pcre /opt/mx-box/command_filter.pcre
COPY postfix/transport /opt/mx-box/transport
COPY postfix/aliases /opt/mx-box/aliases
COPY milter/entrypoint.sh /opt/mx-box/entrypoint.sh
COPY milter/store_mail.py /opt/mx-box/store_mail.py
COPY milter/email_validator.py /opt/mx-box/email_validator.py
COPY milter/primitivemail_milter.py /opt/mx-box/primitivemail_milter.py
COPY scripts/pipe-transport/store-mail-wrapper.sh /opt/mx-box/store-mail-wrapper.sh
COPY scripts/pipe-transport/store-mail-wrapper-debug.sh /opt/mx-box/store-mail-wrapper-debug.sh
COPY scripts/pipe-transport/store-mail.sh /opt/mx-box/store-mail.sh
COPY scripts/pipe-transport/store-mail-debug.sh /opt/mx-box/store-mail-debug.sh
COPY scripts/pipe-transport/test-pipe.sh /opt/mx-box/test-pipe.sh
COPY scripts/pipe-transport/debug-delivery.sh /opt/mx-box/debug-delivery.sh

RUN chmod +x /opt/mx-box/entrypoint.sh /opt/mx-box/store_mail.py /opt/mx-box/primitivemail_milter.py /opt/mx-box/store-mail-wrapper.sh /opt/mx-box/store-mail-wrapper-debug.sh /opt/mx-box/store-mail.sh /opt/mx-box/store-mail-debug.sh /opt/mx-box/test-pipe.sh /opt/mx-box/debug-delivery.sh

# Postfix spool dirs
RUN mkdir -p /var/spool/postfix /var/lib/postfix && \
    chown -R postfix:postfix /var/spool/postfix /var/lib/postfix

EXPOSE 25 9901

# Healthcheck: container is healthy once postfix is listening on :25 AND has
# written its log file. This gates postfix-exporter's start via compose's
# `depends_on: condition: service_healthy` — without it, the exporter races
# primitivemail and crashloops ~5× trying to open /var/log/postfix.log before
# postfix has created it. start-period tolerates the ~5s entrypoint (TLS cert
# generation, milter startup wait, postfix launch); retries give slower boxes
# more headroom.
HEALTHCHECK --interval=3s --timeout=3s --start-period=5s --retries=20 \
    CMD test -f /var/log/postfix.log && ss -tln 2>/dev/null | grep -q ":25 " || exit 1

CMD ["/opt/mx-box/entrypoint.sh"]
