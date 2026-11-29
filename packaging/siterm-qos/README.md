# siterm-qos

Shapes SENSE Layer 3 traffic inside one network namespace, for example an XRootD
pod on Multus. It is one Python file and does only QoS. It does not need a SiteRM
Agent in the container.

```bash
dnf install -y python3 iproute iproute-tc openssl
install -m 755 siterm-qos /usr/local/bin/siterm-qos
install -m 644 siterm-qos.conf /etc/siterm-qos.conf   # set SITERM_FRONTEND and SITERM_SITENAME
siterm-qos --dry-run                                  # logs in, prints the tc commands, changes nothing
siterm-qos                                            # runs as a service, needs NET_ADMIN
```

Installation in your own image, as a second container, with Docker and in named
network namespaces: https://sdn-sense.dev/optional-install/siterm-qos/
