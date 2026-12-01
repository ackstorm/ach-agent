# SPDX-License-Identifier: Apache-2.0
"""Metrics of the channel adapters."""

from prometheus_client import Counter

CHANNEL_INBOUND = Counter(
    "ach_agent_channel_inbound_events_total",
    "Events received per channel adapter, labeled by channel name and event type",
    ["channel", "type"],
)

DELIVERY_FAILURES = Counter(
    "ach_agent_channel_delivery_failures_total",
    "Result deliveries that did not get a 2xx response, labeled by channel name",
    ["channel"],
)
