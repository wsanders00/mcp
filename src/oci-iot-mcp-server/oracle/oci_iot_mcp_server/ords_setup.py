"""Find the configured Oracle IAM issuer without reading ORDS secrets or editing configuration."""
import argparse
from urllib.parse import urlsplit

from .endpoint_validation import build_identity_token_url


class SetupError(ValueError):
    """Operator-safe guidance, containing no service response text."""


def _matches(domain, host):
    for field in ("url", "home_region_url"):
        value = getattr(domain, field, None)
        if not isinstance(value, str):
            continue
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.netloc == host
                and parsed.path in ("", "/") and not parsed.query and not parsed.fragment):
            return True
    return False


def find_identity_domain(client, *, host, compartment_id, identity_domain_id=None):
    build_identity_token_url(host)
    if identity_domain_id:
        detail = client.get_domain(identity_domain_id).data
        if _matches(detail, host) and getattr(detail, "lifecycle_state", None) == "ACTIVE":
            return detail
        raise SetupError("The supplied IAM domain is not active or does not match the configured host.")
    ids = set()
    for field in ("url", "home_region_url"):
        page = None
        seen = set()
        for _ in range(20):
            response = client.list_domains(compartment_id, **{field: f"https://{host}", "page": page})
            for domain in response.data:
                ids.add(domain.id)
                if len(ids) > 200:
                    raise SetupError("IAM search too broad; supply a known IAM domain OCID.")
            page = response.headers.get("opc-next-page")
            if not page:
                break
            if page in seen:
                raise SetupError("IAM search is incomplete; supply a known IAM domain OCID.")
            seen.add(page)
        else:
            raise SetupError("IAM search exceeded its page bound; supply a known IAM domain OCID.")
    matches = []
    for domain_id in ids:
        detail = client.get_domain(domain_id).data
        if _matches(detail, host) and getattr(detail, "lifecycle_state", None) == "ACTIVE":
            matches.append(detail)
    if len(matches) != 1:
        raise SetupError("IAM match absent or ambiguous; check compartment access or supply a known IAM domain OCID.")
    return matches[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    selectors = parser.add_mutually_exclusive_group(required=True)
    selectors.add_argument("--iot-domain-id")
    selectors.add_argument("--iot-domain-name")
    parser.add_argument("--compartment-id")
    parser.add_argument("--iam-compartment-id")
    parser.add_argument("--identity-domain-id")
    args = parser.parse_args(argv)
    from .auth import build_auth_context
    from .domain_context import resolve_domain_context_for_tool
    import oci
    import os
    # Existing resolver uses the selected process profile; this module is a standalone operator process.
    previous_profile = os.environ.get("OCI_CONFIG_PROFILE")
    os.environ["OCI_CONFIG_PROFILE"] = args.profile
    try:
        context = resolve_domain_context_for_tool(
            iot_domain_id=args.iot_domain_id, iot_domain_display_name=args.iot_domain_name,
            compartment_id=args.compartment_id, include_readiness=False)
        if context.get("ok") is False:
            raise SetupError("IoT domain resolution failed; check the exact name, compartment and access.")
        host = context.get("db_allowed_identity_domain_host")
        if not host:
            raise SetupError("IoT domain has no ORDS identity host. Configure ORDS access in the control plane first.")
        try:
            build_identity_token_url(host)
        except ValueError:
            raise SetupError("IoT identity host is invalid. Have the operator correct its Oracle IAM hostname.") from None
        auth = build_auth_context(profile_name=args.profile)
        compartment = args.iam_compartment_id or auth.config.get("tenancy") or getattr(auth, "tenancy_id", None)
        if not compartment and not args.identity_domain_id:
            raise SetupError("Supply --iam-compartment-id for IAM discovery.")
        client = oci.identity.IdentityClient(auth.config, signer=auth.signer)
        match = find_identity_domain(client, host=host, compartment_id=compartment,
                                     identity_domain_id=args.identity_domain_id)
        print(f"IoT domain {context.get('iot_domain_display_name')!r} ({context['iot_domain_id']!r})")
        scope = getattr(match, "compartment_id", None) or compartment
        print(f"IAM compartment {scope!r}, domain {match.display_name!r} ({match.id!r})")
        print(f"Configured identity host {host}")
        print("IAM matching does not establish ownership of the OAuth application or ORDS user.")
        answer = input("Independently verify that BOTH belong to this host. Type the exact host to approve: ")
        if answer != host:
            return 1
        print(f"OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS={host}")
        print("Persist this assignment in the existing named launch configuration and restart once.")
        return 0
    except (EOFError, KeyboardInterrupt):
        return 1
    except SetupError as exc:
        print(str(exc))
        return 1
    except oci.exceptions.ServiceError:
        print("IAM or IoT access denied or unavailable. Check the selected profile, compartment policies and domain OCID; no assignment emitted.")
        return 1
    except Exception:
        print("Setup failed. Check IoT configuration, IAM scope/access and the exact domain selector; no assignment emitted.")
        return 1
    finally:
        if previous_profile is None:
            os.environ.pop("OCI_CONFIG_PROFILE", None)
        else:
            os.environ["OCI_CONFIG_PROFILE"] = previous_profile


if __name__ == "__main__":
    raise SystemExit(main())
