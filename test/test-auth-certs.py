"""Regression tests for SiteRMLibs.Auth certificate chain handling, DN rendering and DN/IP authorization.

No SiteFE instance, config, or database required. Certificates are generated in memory.
"""

import datetime
import unittest
from types import SimpleNamespace
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from OpenSSL import crypto
from SiteRMLibs.Auth import (
    AuthHandler,
    client_ip_allowed,
    load_cert,
    load_cert_chain,
    load_cert_info,
    name_to_openssl,
    normPermissions,
    verify_cert_chain,
)
from SiteRMLibs.CustomExceptions import IssuesWithAuth
from SiteRMLibs.MainUtilities import getUTCnow

# pylint: disable=protected-access


def _name(*rdns):
    """Build an x509.Name from (oid, value) pairs."""
    return x509.Name([x509.NameAttribute(oid, value) for oid, value in rdns])


def _cert(subject, issuer, key, signkey, isca):
    """Create a certificate for subject/key signed by issuer/signkey."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=isca, path_length=None), critical=True)
        .sign(signkey, hashes.SHA256())
    )


def _pem(cert):
    """PEM text of a certificate."""
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class CertChainTest(unittest.TestCase):
    """Client certs issued by an intermediate CA verify when the intermediate is sent along (94801f8, 435b276)."""

    @classmethod
    def setUpClass(cls):
        """Build a root -> intermediate -> leaf chain and a root-only store."""
        rootkey, interkey, leafkey = (ec.generate_private_key(ec.SECP256R1()) for _ in range(3))
        cls.rootname = _name((NameOID.COMMON_NAME, "Test Root CA"))
        cls.intername = _name((NameOID.COMMON_NAME, "Test Intermediate CA"))
        cls.leafname = _name((NameOID.DOMAIN_COMPONENT, "org"), (NameOID.DOMAIN_COMPONENT, "example"), (NameOID.COMMON_NAME, "host.example.org"))
        root = _cert(cls.rootname, cls.rootname, rootkey, rootkey, True)
        inter = _cert(cls.intername, cls.rootname, interkey, rootkey, True)
        cls.leaf = _cert(cls.leafname, cls.intername, leafkey, interkey, False)
        cls.leafpem = _pem(cls.leaf)
        cls.chainpem = cls.leafpem + _pem(inter)
        cls.store = crypto.X509Store()
        cls.store.add_cert(crypto.X509.from_cryptography(root))

    def test_chain_split(self):
        """A leaf+intermediate PEM loads as two certificates, leaf first."""
        chain = load_cert_chain(self.chainpem)
        self.assertEqual(len(chain), 2)
        self.assertEqual(chain[0].get_subject().CN, "host.example.org")
        self.assertEqual(len(load_cert_chain(self.leafpem)), 1)

    def test_leaf_with_intermediate_verifies(self):
        """The intermediate sent with the leaf completes the chain to a root-only store."""
        verify_cert_chain(self.chainpem, self.store)

    def test_leaf_alone_fails(self):
        """Without the intermediate the chain does not verify."""
        with self.assertRaises(crypto.X509StoreContextError):
            verify_cert_chain(self.leafpem, self.store)

    def test_dn_rendering(self):
        """DC components render as DC= (not domainComponent=) and fullDN is issuer+subject (1b31b0c)."""
        self.assertEqual(name_to_openssl(self.leafname), "/DC=org/DC=example/CN=host.example.org")
        info = load_cert_info(load_cert(self.leafpem))
        self.assertEqual(info["subject"], "/DC=org/DC=example/CN=host.example.org")
        self.assertEqual(info["issuer"], "/CN=Test Intermediate CA")
        self.assertEqual(info["fullDN"], "/CN=Test Intermediate CA/DC=org/DC=example/CN=host.example.org")
        self.assertLess(info["notBefore"], info["notAfter"])


def _gitconf(auth=None, authre=None):
    """Fake GitConfig object exposing the AUTH/AUTH_RE sections."""
    config = {}
    if auth:
        config["AUTH"] = auth
    if authre:
        config["AUTH_RE"] = authre
    return SimpleNamespace(config=config)


def _handler(gitconf):
    """AuthHandler with only the DN authorization state."""
    handler = AuthHandler.__new__(AuthHandler)
    handler.allowedCerts = {}
    handler.allowedWCerts = {}
    handler.loadTime = None
    with mock.patch("SiteRMLibs.Auth.getGitConfig", return_value=gitconf):
        handler.loadAuthorized()
    return handler


def _reload(handler, gitconf):
    """Force the hourly reload with a new config."""
    handler.loadTime = "expired"
    with mock.patch("SiteRMLibs.Auth.getGitConfig", return_value=gitconf):
        handler.loadAuthorized()


EXACTDN = "/CN=Test CA/CN=user1"
WILDDN = r"/CN=Test CA/CN=.*\.example\.org"


class DNAuthorizationTest(unittest.TestCase):
    """AUTH (exact DN) and AUTH_RE (regex DN) users map to permissions and follow config reloads."""

    def test_exact_and_wildcard_match(self):
        """Exact DN and regex DN users are authorized with normalized permissions; others are refused."""
        handler = _handler(_gitconf({"u1": {"full_dn": EXACTDN, "permissions": "rw"}}, {"robots": {"full_dn": WILDDN, "permissions": "r"}}))
        with mock.patch.object(handler, "loadAuthorized"):
            self.assertEqual(handler.checkAuthorized({"fullDN": EXACTDN})["username"], "u1")
            self.assertEqual(handler.checkAuthorized({"fullDN": EXACTDN})["permissions"], 3)
            self.assertEqual(handler.checkAuthorized({"fullDN": "/CN=Test CA/CN=a.example.org"})["username"], "robots")
            with self.assertRaises(IssuesWithAuth):
                handler.checkAuthorized({"fullDN": "/CN=Other CA/CN=user1"})

    def test_bad_permission_entry_skipped(self):
        """A user with an unknown permission flag is dropped instead of breaking the whole list."""
        handler = _handler(_gitconf({"bad": {"full_dn": "/CN=x", "permissions": "superuser"}, "u1": {"full_dn": EXACTDN, "permissions": "r"}}))
        self.assertNotIn("/CN=x", handler.allowedCerts)
        self.assertIn(EXACTDN, handler.allowedCerts)
        with self.assertRaises(IssuesWithAuth):
            normPermissions("superuser")

    def test_removed_exact_user_revoked_on_reload(self):
        """An AUTH user removed from the site config loses access at the next reload."""
        handler = _handler(_gitconf({"u1": {"full_dn": EXACTDN, "permissions": "r"}}))
        _reload(handler, _gitconf())
        with mock.patch.object(handler, "loadAuthorized"), self.assertRaises(IssuesWithAuth):
            handler.checkAuthorized({"fullDN": EXACTDN})

    # Known bug at HEAD: loadAuthorized never clears allowedWCerts, so a removed AUTH_RE user stays authorized until restart. Remove the decorator once fixed.
    @unittest.expectedFailure
    def test_removed_wildcard_user_revoked_on_reload(self):
        """An AUTH_RE user removed from the site config loses access at the next reload (#490, #496)."""
        handler = _handler(_gitconf(authre={"robots": {"full_dn": WILDDN, "permissions": "r"}}))
        _reload(handler, _gitconf())
        with mock.patch.object(handler, "loadAuthorized"), self.assertRaises(IssuesWithAuth):
            handler.checkAuthorized({"fullDN": "/CN=Test CA/CN=a.example.org"})


class CertValidityTest(unittest.TestCase):
    """validateCertificate rejects incomplete, not-yet-valid and expired certificate info."""

    def setUp(self):
        """Handler with one exact-DN user and valid certificate info."""
        self.handler = _handler(_gitconf({"u1": {"full_dn": EXACTDN, "permissions": "r"}}))
        now = getUTCnow()
        self.info = {"subject": "/CN=user1", "issuer": "/CN=Test CA", "fullDN": EXACTDN, "notBefore": now - 60, "notAfter": now + 3600}

    def test_valid(self):
        """A valid, authorized certificate gets its permissions attached."""
        with mock.patch.object(self.handler, "loadAuthorized"):
            self.assertEqual(self.handler.validateCertificate(dict(self.info))["permissions"]["username"], "u1")

    def test_rejected(self):
        """Missing fields, future notBefore and past notAfter are refused."""
        now = getUTCnow()
        cases = {"missing": {k: v for k, v in self.info.items() if k != "notAfter"}, "future": dict(self.info, notBefore=now + 600), "expired": dict(self.info, notAfter=now - 1)}
        for label, info in cases.items():
            with self.subTest(label), mock.patch.object(self.handler, "loadAuthorized"), self.assertRaises(IssuesWithAuth):
                self.handler.validateCertificate(info)


class AllowedIPTest(unittest.TestCase):
    """Optional allowed_ips restricts where a credential can be used from."""

    def test_client_ip_allowed(self):
        """CIDR and single-host entries match; no list means unrestricted; invalid input raises."""
        self.assertTrue(client_ip_allowed("10.0.0.5", []))
        self.assertTrue(client_ip_allowed("10.0.0.5", ["10.0.0.0/24"]))
        self.assertTrue(client_ip_allowed("2001:db8::5", ["10.0.0.0/24", "2001:db8::/64"]))
        self.assertTrue(client_ip_allowed("10.0.0.5", ["10.0.0.5"]))
        self.assertFalse(client_ip_allowed("10.0.1.5", ["10.0.0.0/24"]))
        with self.assertRaises(IssuesWithAuth):
            client_ip_allowed("not-an-ip", ["10.0.0.0/24"])
        with self.assertRaises(IssuesWithAuth):
            client_ip_allowed("10.0.0.5", ["bad-entry"])

    def test_validate_allowed_ip(self):
        """A restricted credential needs a known, allowed client IP."""
        user = {"permissions": {"username": "u1", "allowed_ips": ["10.0.0.0/24"]}}
        AuthHandler.validateAllowedIP(user, "10.0.0.7")
        AuthHandler.validateAllowedIP({"permissions": {"username": "u2"}}, "unknown")
        for client in ("unknown", "", "192.168.1.1"):
            with self.subTest(client), self.assertRaises(IssuesWithAuth):
                AuthHandler.validateAllowedIP(user, client)


if __name__ == "__main__":
    unittest.main()
