# Host QoS

Host QoS gives an IP range a guaranteed floor (commit) and a ceiling (max) on the hosts that carry it. A typical use is one XRootD or CmsD instance per VO, each in its own namespace or pod with its own IPv6 range: each range gets its own share of the NIC, and idle bandwidth is borrowed through HTB.

You book it on the SiteRM Frontend. SENSE-O is not needed. The request names a range, not an interface:

- **Site scope** (`"host": null`): every live host with QoS enabled that carries the range gets a share. Commit and max are split by NIC speed.
- **Host scope** (`"host": "<hostname>"`): only that host, on whichever of its NICs carries the range.

The Frontend turns the request into a normal delta. The bandwidth shows up in the model (SENSE-O sees it and does not offer it again for VLAN paths), and each Agent writes the matching FireQOS classes.

## Before you start

On every host that should apply the classes, in the Agent config in Git:

```yaml
agent:
  interfaces: [bond0] # the NIC that carries the traffic
  noqos: false # QoS is applied
  norules: false # the Ruler applies rules (QoS runs inside it)
bond0:
  bwParams:
    maximumCapacity: 200000 # Mbit/s; defaults to the link speed
    reservedCapacity: 1000 # kept for traffic outside any class
qos:
  shaping: bidirectional # or ingress / egress
  hostqos_interfaces: # ranges Host QoS may shape on this host
    v2003: # device the traffic leaves through (VLAN, bridge or macvlan master, or the NIC)
      master_intf: bond0 # NIC in agent.interfaces whose capacity is used
      ipv6_range: [2605:d9c0:6:2003::1:11/128, 2605:d9c0:6:2003::1:21/128] # a string or a list
      ipv4_range: [198.32.43.98/32, 198.32.43.106/32]
```

Only ranges in `qos.hostqos_interfaces` can be booked. NIC addresses that the Agent reports do not count (the Agent cannot see pod or container addresses), and neither do the SENSE ranges in `qos.interfaces`. Ranges that SENSE controls stay under SENSE: a `hostqos_interfaces` range that overlaps a `qos.interfaces` range is ignored.

A booking lands on every live host where a booked prefix overlaps a declared range, and each host shapes only the overlap.

For example, when each host runs its own XRootD pods on a shared public VLAN, each host declares its pods' addresses (/128 and /32). A booking for the whole range then reaches every host, each host shapes only its own pods, and commit and max are split by NIC speed. A booking for one address with `host` set reaches that pod only.

Host QoS changes need admin permission on the Frontend. To create a local admin user, run inside the Frontend container:

```bash
siterm-usertool create hostqos-admin --permission a
```

It asks for the password.

## Log in

```bash
FE=https://sense-dev-caltechprod.nrp-nautilus.io
SITE=T2_US_Caltech_DEV
read -r -s -p "Password: " PW; echo
TOKEN=$(jq -n --arg p "$PW" '{username: "hostqos-admin", password: $p}' \
  | curl -s -X POST "$FE/auth/login" -H 'Content-Type: application/json' --data-binary @- \
  | jq -r .access_token)
unset PW
H=(-H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json')
```

The login path is `/auth/login`. All other calls are under `/api/<site>/`.

## Book 5 Gbit/s

This guarantees 5 Gbit/s to `2605:d9c0:6:2640:a::/80` on `transfer-11`. With `max` equal to `commit` the class is also capped at 5 Gbit/s. Set `max` higher to let it borrow idle bandwidth. `commit` and `max` go up to 10000 Gbit/s.

```bash
cat > atlas-5g.json <<'EOF'
{
  "kind": "hostqos",
  "alias": "atlas",
  "host": "transfer-11.ultralight.org",
  "classes": [
    {"name": "atlas", "prefixes": ["2605:d9c0:6:2640:a::/80"], "commit": 5, "max": 5, "unit": "gbps"}
  ]
}
EOF
```

Check first with a dry run. It books nothing and shows where each class lands:

```bash
curl -s -X POST "$FE/api/$SITE/intents?dry_run=true" "${H[@]}" --data-binary @atlas-5g.json | jq '.classes[].placement'
```

```json
[
  {
    "node": "transfer-11.ultralight.org",
    "port": "bond0",
    "commit": 5000,
    "max": 5000,
    "prefixes": ["2605:d9c0:6:2640:a::/80"]
  }
]
```

Then submit it. Keep the returned ID:

```bash
ID=$(curl -s -X POST "$FE/api/$SITE/intents" "${H[@]}" -H "Idempotency-Key: $(uuidgen)" \
  --data-binary @atlas-5g.json | jq -r .id)
curl -s "$FE/api/$SITE/intents/$ID" "${H[@]}" | jq '{state, error}'
```

The state moves from `committed` through `activating` to `activated`, usually within a minute. Send the same `Idempotency-Key` again if a submit times out; a retry with the same key never books twice.

Optional fields: `"schedule": {"start": "2027-01-15T08:00:00Z", "end": "2027-02-01T00:00:00Z"}` (UTC, RFC 3339; no schedule means from now, no end), and up to 16 classes per request.

## Change it to 8 Gbit/s

Send the full new class list with `PATCH`. The booking keeps its ID and class URIs, and each Agent changes the rates in one FireQOS reload, which leaves the class unshaped for about half a second. `If-Match` takes the `ETag` from the last `GET`: a stale ETag gives `412`, and another change or delete still in flight gives `409 change-in-progress`.

```bash
ETAG=$(curl -s -D - -o /dev/null "$FE/api/$SITE/intents/$ID" "${H[@]}" | awk 'tolower($1)=="etag:" {print $2}' | tr -d '\r')
curl -s -X PATCH "$FE/api/$SITE/intents/$ID" "${H[@]}" -H "If-Match: $ETAG" \
  -H "Content-Type: application/merge-patch+json" \
  --data '{"classes": [{"name": "atlas", "prefixes": ["2605:d9c0:6:2640:a::/80"], "commit": 8, "max": 8, "unit": "gbps"}]}' | jq .state
```

Add `?dry_run=true` to see the new placement first. The state goes back to `committed` and reaches `activated` once every host has applied the new rates. If the change fails, the booking keeps its old classes and `error` says why.

## See what is applied

| What                                                                     | Call                                                                                                   |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------ |
| A booking and its state                                                  | `GET /api/<site>/intents/<id>`                                                                         |
| All bookings (path builder and host QoS)                                 | `GET /api/<site>/intents`                                                                              |
| Classes and share one host applies, with its last reported state         | `GET /api/<site>/frontend/hostqos?hostname=<host>`                                                     |
| State each host reported, per class and NIC                              | `GET /api/<site>/frontend/activedeltas`, under `output.hostqos.<class>.<scope>.qos._params.hoststates` |
| FireQOS counters per class (bytes, packets, drops, overlimits, requeues) | `GET /api/<site>/frontend/qosstats?hostname=<host>`                                                    |
| The same counters for Prometheus                                         | `GET /api/<site>/frontend/qosstats?format=prometheus`                                                  |

The web UI has the same flow on the **Host QoS** page (`/hostqos.html`): pick the scope, fill in the classes, preview the placement, submit, and follow the per-host states.

On the host, the Agent writes the classes into `/etc/firehol/fireqos.conf` (one `interface46` block per device and direction, classes `hq0`, `hq1`, ...). When a device also carries a SENSE L3 request, the host QoS classes go into the same block ahead of the L3 classes. The counters come from `tc -s class show` on those devices.

## When a request is refused

Errors are RFC 9457 problem documents. `errors[].pointer` names the field.

| `type` ends with                                   | Meaning                                                                                                                                                    |
| -------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `range-not-found`                                  | No live host with QoS enabled carries the prefix (check `qos.hostqos_interfaces` on the host, and that the Agent reported in the last 5 minutes).          |
| `prefix-in-use`                                    | The prefix overlaps a class that is already booked for an overlapping time and scope.                                                                      |
| `address-in-use`                                   | A VLAN connection assigned an address inside the prefix.                                                                                                   |
| `insufficient-bandwidth`                           | Commits on a NIC would exceed its capacity. The message lists capacity, VLAN and host QoS use.                                                             |
| `share-below-minimum`                              | The max is too small to split over the NICs that carry the range: each NIC shapes at least its minimum rate. The message lists the NICs and their minimum. |
| `change-in-progress`                               | Another change or delete of this booking is still being applied. Read the booking again and retry.                                                         |
| `unknown-host`, `qos-disabled`, `host-unavailable` | The host in a host-scope request does not exist, has `noqos: true`, or has not reported recently.                                                          |
| HTTP 403                                           | The user is not admin.                                                                                                                                     |

If a class is accepted but does not fit on a host when it is applied (for example after a range moved), the Agent scales it down and reports `activate-error` for that host.

## Where the classes are shaped

Bandwidth is charged to `master_intf`. The FireQOS classes go on the device named by the entry key (`v2003` above). Name the entry after the VLAN, bridge or macvlan master device the traffic leaves through, or after the NIC for addresses on the NIC itself. On the NIC, frames from a VLAN device are already 802.1Q-tagged and the FireQOS IPv6 matches would not see them.

If that device does not exist on the host, the Agent leaves the class out of `fireqos.conf` and reports `activate-error` for it; other classes are not affected. A class with `hq*` byte counters that stay at 0 in `/frontend/qosstats` while its range has traffic is shaped on the wrong device.

## Templates

`test/hostqos-delta-site.ttl`, `test/hostqos-delta-host.ttl` and `test/hostqos-model.ttl` show the MRML a booking produces. SENSE-O can send the same triples to `/api/<site>/deltas`; the Frontend checks them the same way as a local request. Each class must have `mrs:type` `guaranteedCapped` or `softCapped`, and its URI must start with the URI of the hostqos service it hangs from.
