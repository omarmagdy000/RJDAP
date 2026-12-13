#!/usr/bin/env bash
set -euo pipefail

# Export a readable packet trace excerpt from a loss10 pcap for R1's Mini-RFC walkthrough
PCAP_FILE=$(ls -t results/loss10_*_run1/capture.pcap 2>/dev/null | head -n 1 || true)

if [[ -z "$PCAP_FILE" ]]; then
  echo "No loss10 capture.pcap found. Run loss10 first."
  exit 1
fi

mkdir -p docs/pcap_excerpts
OUT_TXT="docs/pcap_excerpts/loss10_retransmission_excerpt.txt"

if command -v tshark >/dev/null 2>&1; then
  {
    echo "# RJDAP Packet Trace Excerpt (loss10, run 1)"
    echo "# Source file: $PCAP_FILE"
    echo "# Filter: udp.port == 9000"
    echo ""
    tshark -r "$PCAP_FILE" -Y "udp.port == 9000" -c 60
  } > "$OUT_TXT"
  echo "Saved tshark excerpt to $OUT_TXT"
else
  echo "tshark not installed; copy capture.pcap to docs/pcap_excerpts/ directly."
  cp "$PCAP_FILE" "docs/pcap_excerpts/loss10_run1_sample.pcap"
fi
