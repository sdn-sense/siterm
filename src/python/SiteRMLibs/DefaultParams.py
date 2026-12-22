#!/usr/bin/env python3
"""
Default parameters for SiteRM libraries
Title                   : siterm
Author                  : Justas Balcas
Email                   : jbalcas (at) es (dot) net
@Copyright              : Copyright (C) 2025 ESnet
@License                : Apache License, Version 2.0
Date                    : 2025/07/14
"""

# Default parameters for SiteRM libraries
# Defaults for limit queries (used in most of them)
# These are used in various parts of the code to limit the number of results returned from database
LIMIT_DEFAULT = 50
LIMIT_MIN = 1
LIMIT_MAX = 100
# Default parameters for service queries (Identify that service is up and running)
LIMIT_SERVICE_DEFAULT = 500
LIMIT_SERVICE_MIN = 1
LIMIT_SERVICE_MAX = 1000

# Service policies
# Not accept requests if service not updated state for 2 minutes
SERVICE_NOACCEPT_TIMEOUT = 120
# Mark service as down if not updated for 5 minutes
SERVICE_DOWN_TIMEOUT = 300
# Mark service as dead if not updated for 10 minutes
SERVICE_DEAD_TIMEOUT = 600
# Auto refresh of git configuration if changes only every 15 minutes
GIT_CONFIG_REFRESH_TIMEOUT = 900
# Grace period for a continuously not-ready / not-alive SiteRM Frontend before
# the daemon escalates it to a reported FAILED state (and thus an alert). Up to
# this many seconds (10 minutes) of back-to-back HTTPServerNotReady is logged
# only; past it the service reports FAILED so liveness/readiness and central
# monitoring pick it up.
HTTP_SERVER_NOT_READY_ALERT_TIMEOUT = 600
# Time for delta to receive commit message (5 minutes)
DELTA_COMMIT_TIMEOUT = 300
# Time a delta POST waits for PolicyService to accept or reject the delta
DELTA_ACCEPT_TIMEOUT = 50
# Delta POST Idempotency-Key still in progress without any PolicyService result after
# this many seconds (and no queued delta file) is treated as lost, so a retry resubmits it (5 minutes)
IDEMPOTENCY_STALE_TIMEOUT = 300
# Time for delta to be removed from database (1 hour)
DELTA_REMOVE_TIMEOUT = 3600
# Mark BGP monitoring data as stale if not updated for 70 minutes (hourly cycle + margin)
BGP_MONITORING_DOWN_TIMEOUT = 4200
# Time a site wide QoS stop stays in effect unless a shorter runtime is requested (24 hours)
QOS_STOP_DEFAULT = 86400
# Longest a site wide QoS stop can be requested for (24 hours)
QOS_STOP_MAX = 86400
# Slack report of a committed delta: sent as TIMEOUT if no final state 30 minutes after commit
SLACK_REPORT_TIMEOUT = 1800
# Slack report of a committed delta: wait up to 5 minutes after the SiteRM outcome for SENSE-O to reach a final state
SLACK_SENSEO_WAIT = 300
# Slack site summary: a service or host with no state update for 15 minutes is reported as not reporting
SUMMARY_STALE_TIMEOUT = 900
