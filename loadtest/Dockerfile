# Load generator for LOADTEST.md (scenarios A and B). Runs next to the system
# under test on the compose network and talks to it through the proxy, like a
# browser would.
FROM python:3.13-slim
WORKDIR /lt
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY lt ./lt
CMD ["python", "-m", "lt.scenario_a", "--help"]
