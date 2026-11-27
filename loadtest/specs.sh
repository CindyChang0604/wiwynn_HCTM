#!/usr/bin/env bash
# Print the test machine's specification for LOADTEST.md (D-13).
echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
if [ "$(uname)" = "Darwin" ]; then
  echo "host: $(sysctl -n hw.model) / $(sysctl -n machdep.cpu.brand_string)"
  echo "host cpus: $(sysctl -n hw.ncpu) (performance cores: $(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || echo ?))"
  echo "host memory: $(( $(sysctl -n hw.memsize) / 1073741824 )) GB"
  echo "host os: $(sw_vers -productName) $(sw_vers -productVersion) ($(uname -m))"
else
  echo "host: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | xargs)"
  echo "host cpus: $(nproc)"
  echo "host memory: $(( $(grep MemTotal /proc/meminfo | awk '{print $2}') / 1048576 )) GB"
  echo "host os: $(uname -sr)"
fi
echo "docker: $(docker version --format 'client {{.Client.Version}}, server {{.Server.Version}}' 2>/dev/null)"
echo "docker vm: $(docker info --format '{{.NCPU}} cpus, {{.MemTotal}} bytes memory, {{.OperatingSystem}}' 2>/dev/null)"
echo "replicas: api=$(docker compose ps -q api 2>/dev/null | wc -l | xargs), worker=$(docker compose ps -q worker 2>/dev/null | wc -l | xargs)"
echo "load generator: same machine, container on the compose network (through the nginx proxy)"
