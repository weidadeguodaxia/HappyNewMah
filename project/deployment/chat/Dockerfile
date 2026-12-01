ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
COPY contract.py /usr/local/lib/happynewmah/chat_contract.py
COPY runtime_web_chat.py gateway_web_chat.py /usr/local/lib/happynewmah/
COPY feishu_gateway.py /usr/local/lib/happynewmah/feishu_gateway.py
RUN chmod 0644 /usr/local/lib/happynewmah/chat_contract.py /usr/local/lib/happynewmah/runtime_web_chat.py /usr/local/lib/happynewmah/gateway_web_chat.py /usr/local/lib/happynewmah/feishu_gateway.py
USER 10000:10000
