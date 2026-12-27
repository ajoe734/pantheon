FROM python:3.12-slim

WORKDIR /workspace

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Standard library only: no third-party dependencies to lock.
COPY services/__init__.py services/runtime_auth.py services/runtime_auth_inbound.py /workspace/services/
COPY services/monitor-agent/monitor_agent.py /workspace/monitor_agent.py

CMD ["python", "/workspace/monitor_agent.py"]
