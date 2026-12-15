import functools
import re
import time
from jinja2 import Template

from kvmagent import kvmagent
from zstacklib.utils import http
from zstacklib.utils import ip
from zstacklib.utils import iproute
from zstacklib.utils.iproute import NoSuchNamespace
from zstacklib.utils import iptables
from zstacklib.utils import jsonobject
from zstacklib.utils import lock
from zstacklib.utils import log
from zstacklib.utils import shell
from zstacklib.utils import ebtables
from zstacklib.utils import bash
from zstacklib.utils import linux
from zstacklib.utils import thread
from zstacklib.utils.bash import *
from prometheus_client.core import GaugeMetricFamily
import netaddr

logger = log.get_logger(__name__)
EBTABLES_CMD = ebtables.get_ebtables_cmd()
IPTABLES_CMD = iptables.get_iptables_cmd()
IP6TABLES_CMD = iptables.get_ip6tables_cmd()
if not hasattr(time, "monotonic"):
    time.monotonic = getattr(linux, "monotime", time.time)


def get_ebtables_cmd():
    return EBTABLES_CMD
IPV6_DAD_TIMEOUT = 3
IPV6_DAD_INTERVAL = 0.1


class AgentRsp(object):
    def __init__(self):
        self.success = True
        self.error = None


class SyncEipRsp(AgentRsp):
    def __init__(self):
        super(SyncEipRsp, self).__init__()
        self.appliedVipUuids = []

class Eip(object):
    def _ipv6address2tag(self, ip):
        return ip.replace(":", "-")

    def _tag2ipv6address(self, tag):
        return tag.replace("-", ":")

    def parse_eip_string(self, estr):
        nic_ip = ip = vip_uuid = vm_uuid = nic_name = eip_uuid = None
        ws = estr.split(',')
        for w in ws:
            if w.startswith('eip_addr'):
                ip = w.split(':')[1]
            elif w.startswith('vip:'):
                vip_uuid = w.split(':')[1]
            elif w.startswith('vnic_ip'):
                nic_ip = w.split(':')[1]
            elif w.startswith('vm'):
                vm_uuid = w.split(':')[1]
            elif w.startswith('eip:'):
                eip_uuid = w.split(':')[1]
            elif w.startswith('vnic:'):
                nic_name = w.split(':')[1]

        #ipv6 addr has been formatted
        try:
            vipAddr = netaddr.IPAddress(ip)
            version = vipAddr.version
        except Exception as e:
            ip = self._tag2ipv6address(ip)
            version = 6

        try:
            netaddr.IPAddress(nic_ip)
        except Exception as e:
            nic_ip = self._tag2ipv6address(nic_ip)

        # logger.debug('parse_eip_string: {} {} {} {} {} {} {}'.format(ip, vip_uuid, nic_ip, version, vm_uuid, eip_uuid, nic_name))

        return ip, vip_uuid, nic_ip, version, vm_uuid, eip_uuid, nic_name

    def generate_namespace_name(self, bridge, vip):
        return "%s_%s" % (bridge, vip.replace(".", "_"))

    def getPhysicalNicNameFromBridgeName(self, bridgeName):
        return bridgeName.replace('br_', '', 1).split("_")[0]

    def find_matching_namespaces_by_ip(self, ipaddr, version, netns=None):
        if int(version) == 4:
            ns_name_suffix = ipaddr.replace('.', '_')
        else:
            ns_name_suffix = ipaddr

        target_suffix = '_' + ns_name_suffix
        candidates = iproute.IpNetnsShell.list_netns() if netns is None else netns
        return [ns for ns in candidates if ns.endswith(target_suffix)]

    def find_namespace_name_by_ip(self, ipaddr, version):
        matches = self.find_matching_namespaces_by_ip(ipaddr, version)
        if len(matches) > 1:
            logger.warn(
                "multiple namespaces %s matched ip[%s], refusing ambiguous match"
                % (matches, ipaddr)
            )
            return None
        return matches[0] if matches else None

    def set_public_interface_state(self, ns_name, eip_uuid, vip, version, active,
                                   fail_if_missing=True, vip_gateway=None, announce=True):
        if ns_name not in iproute.IpNetnsShell.list_netns():
            if active and fail_if_missing:
                raise Exception("cannot find EIP namespace[%s] for vip[%s]" % (ns_name, vip))
            return False

        netns = iproute.IpNetnsShell(ns_name)
        public_interface = "%s_ei" % eip_uuid[-9:]
        public_outer_interface = "%s_eo" % eip_uuid[-9:]
        if netns.get_mac(public_interface) is None:
            if active and fail_if_missing:
                raise Exception("cannot find EIP public interface[%s] in namespace[%s]" %
                                (public_interface, ns_name))
            return False

        private_interface = "%s_i" % eip_uuid[-9:]
        if active and netns.get_mac(private_interface) is None:
            if fail_if_missing:
                raise Exception("cannot find EIP private interface[%s] in namespace[%s]" %
                                (private_interface, ns_name))
            return False

        if not linux.is_network_device_existing(public_outer_interface):
            if active and fail_if_missing:
                raise Exception("cannot find EIP public outer interface[%s]" %
                                public_outer_interface)
            return False

        if active:
            if int(version) == 6:
                bash_errorout(
                    "ip netns exec {{ns_name}} sysctl -w "
                    "net.ipv6.conf.{{public_interface}}.ndisc_notify=1"
                )
            iproute.set_link_up(public_outer_interface)
            if vip_gateway:
                ip_cmd = "ip" if int(version) == 4 else "ip -6"
                if bash_r("ip netns exec {{ns_name}} {{ip_cmd}} route | "
                          "grep -w default > /dev/null") != 0:
                    bash_errorout("ip netns exec {{ns_name}} {{ip_cmd}} route add "
                                  "default via {{vip_gateway}}")
            if announce:
                self.announce_public_interface(ns_name, eip_uuid, vip, version)
        else:
            iproute.set_link_down(public_outer_interface)
        return True

    def announce_public_interface(self, ns_name, eip_uuid, vip, version):
        public_interface = "%s_ei" % eip_uuid[-9:]
        if int(version) == 6:
            def is_address_ready(_):
                address = bash_o(
                    "ip netns exec {{ns_name}} ip -6 -o addr show "
                    "dev {{public_interface}} to {{vip}}/128"
                ).strip()
                if "dadfailed" in address:
                    raise Exception("IPv6 DAD failed for EIP vip[%s]" % vip)
                return bool(address) and "tentative" not in address

            if not linux.wait_callback_success(
                    is_address_ready,
                    timeout=IPV6_DAD_TIMEOUT,
                    interval=IPV6_DAD_INTERVAL):
                raise Exception("IPv6 DAD did not finish for EIP vip[%s]" % vip)
            return

        private_interface = "%s_i" % eip_uuid[-9:]
        private_gateway = bash_o(
            "ip netns exec {{ns_name}} ip -o -4 addr show dev {{private_interface}} "
            "| awk '/scope global/ {print $4}' | cut -d/ -f1"
        ).strip()
        announce_commands = [
            ("ip netns exec %s arping -q -A -w 2 -c 3 "
             "-I %s %s > /dev/null" % (ns_name, public_interface, vip))
        ]
        if private_gateway:
            announce_commands.append(
                ("ip netns exec %s arping -q -U -w 2 -c 3 "
                 "-I %s %s > /dev/null" %
                 (ns_name, private_interface, private_gateway))
            )
        bash_r(" & ".join(announce_commands) + " & wait")

    def set_eip_public_interface_state(self, eip, active, announce=True):
        ns_name = self.generate_namespace_name(eip.publicBridgeName, eip.vip)
        return self.set_public_interface_state(
            ns_name,
            eip.eipUuid,
            eip.vip,
            eip.ipVersion,
            active,
            active,
            eip.vipGateway,
            announce,
        )

    @bash.in_bash
    @lock.file_lock('/run/xtables.lock')
    def delete_eip_with_ns(self, ns, eip_uuid, version, nic_name):
        dev_base_name = nic_name.replace('vnic', '', 1)
        dev_base_name = dev_base_name.replace(".", "_")

        NIC_NAME = nic_name
        CHAIN_NAME = 'eip-%s-gw' % NIC_NAME
        NS_NAME = ns
        EIP_UUID = eip_uuid[-9:]
        PUB_ODEV = "%s_eo" % (EIP_UUID)
        PRI_ODEV = "%s_o" % (EIP_UUID)

        @bash.in_bash
        def delete_namespace():
            if not NS_NAME:
                return

            def is_missing_namespace_error(err):
                err_msg = str(err)
                return (
                    isinstance(err, NoSuchNamespace) or
                    "No such file" in err_msg or
                    "No such file or directory" in err_msg or
                    "could not be found" in err_msg or
                    "does not exist" in err_msg
                )

            try:
                iproute.IpNetnsShell(NS_NAME).del_netns()
            except Exception as err:
                if is_missing_namespace_error(err):
                    return
                raise

        @bash.in_bash
        def delete_outer_dev():
            if linux.is_network_device_existing(PUB_ODEV):
                iproute.delete_link_no_error(PUB_ODEV)
            if linux.is_network_device_existing(PRI_ODEV):
                iproute.delete_link_no_error(PRI_ODEV)

        @bash.in_bash
        def delete_arp_rules():
            if bash_r(EBTABLES_CMD + ' -t nat -L {{CHAIN_NAME}} >/dev/null 2>&1') == 0:
                RULE = "-i {{NIC_NAME}} -j {{CHAIN_NAME}}"
                bash_r(EBTABLES_CMD + " -t nat -D PREROUTING {{RULE}}")
                RULE_ARP = "-p ARP -i {{NIC_NAME}} -j {{CHAIN_NAME}}"
                bash_r(EBTABLES_CMD + " -t nat -D PREROUTING {{RULE_ARP}}")

                bash_r(EBTABLES_CMD + ' -t nat -F {{CHAIN_NAME}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{CHAIN_NAME}}')

            PRI_ODEV_CHAIN = "eip-{{PRI_ODEV}}-gw"
            if bash_r(EBTABLES_CMD + ' -t nat -L {{PRI_ODEV_CHAIN}} >/dev/null 2>&1') == 0:
                RULE = "-i {{PRI_ODEV}} -j {{PRI_ODEV_CHAIN}}"
                bash_r(EBTABLES_CMD + " -t nat -D PREROUTING {{RULE}}")
                RULE_ARP = "-p ARP -i {{PRI_ODEV}} -j {{PRI_ODEV_CHAIN}}"
                bash_r(EBTABLES_CMD + " -t nat -D PREROUTING {{RULE_ARP}}")

                bash_r(EBTABLES_CMD + ' -t nat -F {{PRI_ODEV_CHAIN}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{PRI_ODEV_CHAIN}}')

            for BLOCK_DEV in [PRI_ODEV, PUB_ODEV, NIC_NAME]:
                BLOCK_CHAIN_NAME = 'eip-{{BLOCK_DEV}}-arp'

                if bash_r(EBTABLES_CMD + ' -t nat -L {{BLOCK_CHAIN_NAME}} > /dev/null 2>&1') == 0:
                    RULE = '-p ARP -o {{BLOCK_DEV}} -j {{BLOCK_CHAIN_NAME}}'
                    if bash_r(EBTABLES_CMD + " -t nat -L POSTROUTING | grep -- '{{RULE}}' > /dev/null") == 0:
                        bash_r(EBTABLES_CMD + ' -t nat -D POSTROUTING {{RULE}}')

                    bash_r(EBTABLES_CMD + ' -t nat -F {{BLOCK_CHAIN_NAME}}')
                    bash_r(EBTABLES_CMD + ' -t nat -X {{BLOCK_CHAIN_NAME}}')

            # cleanup legacy chain names (without eip- prefix)
            OLD_CHAIN_NAME = '{{NIC_NAME}}-gw'
            if bash_r(EBTABLES_CMD + ' -t nat -L {{OLD_CHAIN_NAME}} >/dev/null 2>&1') == 0:
                OLD_RULE = "-i {{NIC_NAME}} -j {{OLD_CHAIN_NAME}}"
                if bash_r(EBTABLES_CMD + " -t nat -L PREROUTING | grep -- '{{OLD_RULE}}' > /dev/null") == 0:
                    bash_r(EBTABLES_CMD + ' -t nat -D PREROUTING {{OLD_RULE}}')
                bash_r(EBTABLES_CMD + ' -t nat -F {{OLD_CHAIN_NAME}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{OLD_CHAIN_NAME}}')

            OLD_PRI_ODEV_CHAIN = "{{PRI_ODEV}}-gw"
            if bash_r(EBTABLES_CMD + ' -t nat -L {{OLD_PRI_ODEV_CHAIN}} >/dev/null 2>&1') == 0:
                OLD_RULE = "-i {{PRI_ODEV}} -j {{OLD_PRI_ODEV_CHAIN}}"
                if bash_r(EBTABLES_CMD + " -t nat -L PREROUTING | grep -- '{{OLD_RULE}}' > /dev/null") == 0:
                    bash_r(EBTABLES_CMD + ' -t nat -D PREROUTING {{OLD_RULE}}')
                bash_r(EBTABLES_CMD + ' -t nat -F {{OLD_PRI_ODEV_CHAIN}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{OLD_PRI_ODEV_CHAIN}}')

            for BLOCK_DEV in [PRI_ODEV, PUB_ODEV, NIC_NAME]:
                OLD_BLOCK_CHAIN = '{{BLOCK_DEV}}-arp'
                if bash_r(EBTABLES_CMD + ' -t nat -L {{OLD_BLOCK_CHAIN}} > /dev/null 2>&1') == 0:
                    OLD_RULE = '-p ARP -o {{BLOCK_DEV}} -j {{OLD_BLOCK_CHAIN}}'
                    if bash_r(EBTABLES_CMD + " -t nat -L POSTROUTING | grep -- '{{OLD_RULE}}' > /dev/null") == 0:
                        bash_r(EBTABLES_CMD + ' -t nat -D POSTROUTING {{OLD_RULE}}')
                    bash_r(EBTABLES_CMD + ' -t nat -F {{OLD_BLOCK_CHAIN}}')
                    bash_r(EBTABLES_CMD + ' -t nat -X {{OLD_BLOCK_CHAIN}}')

        @bash.in_bash
        def delete_ipv6_rules():
            CHAIN_NAME_V6 = 'eip-%s-gw6' % NIC_NAME
            if bash_r(EBTABLES_CMD + ' -t nat -L {{CHAIN_NAME_V6}} >/dev/null 2>&1') == 0:
                RULE_V6 = "-p IPv6 -i {{NIC_NAME}} -j {{CHAIN_NAME_V6}}"
                bash_r(EBTABLES_CMD + ' -t nat -D PREROUTING {{RULE_V6}}')
                RULE = "-i {{NIC_NAME}} -j {{CHAIN_NAME_V6}}"
                bash_r(EBTABLES_CMD + ' -t nat -D PREROUTING {{RULE}}')

                bash_r(EBTABLES_CMD + ' -t nat -F {{CHAIN_NAME_V6}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{CHAIN_NAME_V6}}')
            self._cleanup_legacy_ipv6_in_shared_gw_chain(NIC_NAME)
            # cleanup legacy chain name (without eip- prefix)
            OLD_CHAIN_NAME = '{{NIC_NAME}}-gw'
            if bash_r(EBTABLES_CMD + ' -t nat -L {{OLD_CHAIN_NAME}} >/dev/null 2>&1') == 0:
                OLD_RULE = "-i {{NIC_NAME}} -j {{OLD_CHAIN_NAME}}"
                if bash_r(EBTABLES_CMD + " -t nat -L PREROUTING | awk -v rule='{{OLD_RULE}}' '{gsub(/^[[:space:]]+|[[:space:]]+$/, \"\"); if ($0 == rule) found=1} END {exit !found}'") == 0:
                    bash_r(EBTABLES_CMD + ' -t nat -D PREROUTING {{OLD_RULE}}')
                bash_r(EBTABLES_CMD + ' -t nat -F {{OLD_CHAIN_NAME}}')
                bash_r(EBTABLES_CMD + ' -t nat -X {{OLD_CHAIN_NAME}}')

        delete_namespace()
        delete_outer_dev()
        if version == 4:
            delete_arp_rules()
        else:
            delete_ipv6_rules()

    @bash.in_bash
    def delete_eip(self, eip):
        ns = self.generate_namespace_name(eip.publicBridgeName, eip.vip)

        def del_bridge_fdb_entry_for_pri_idev():
            EIP_UUID = eip.eipUuid[-9:]
            PRI_IDEV = "%s_i" % (EIP_UUID)

            # private nic is not vf nic, no need to add fdb
            if not eip.addfdb:
                return

            # get mac address of inner dev
            try:
                INNER_MAC = iproute.IpNetnsShell(ns).get_mac(PRI_IDEV)
            except:
                logger.error("cannot get mac address of " + PRI_IDEV)
                return

            r, PHY_DEV, e = bash_roe(
                "bridge fdb show |grep %s | grep self | awk '{print $3}'" % INNER_MAC)
            if r != 0:
                logger.error("cannot get physical interface name for mac %s ")
                return

            PHY_DEV = PHY_DEV.strip(' \t\n\r').split("\n")[0]

            # del bridge fdb entry for PRI_IDEV
            iproute.del_fdb_entry(PHY_DEV, INNER_MAC)

        del_bridge_fdb_entry_for_pri_idev()
        self.delete_eip_with_ns(ns, eip.eipUuid, eip.ipVersion, eip.nicName)

    @bash.in_bash
    def delete_orphan_fdb_if_needed(self, ns_name, eip_uuid):
        if not ns_name:
            return
        pri_idev = "%s_i" % eip_uuid[-9:]
        try:
            inner_mac = iproute.IpNetnsShell(ns_name).get_mac(pri_idev)
        except Exception:
            return
        if not inner_mac:
            return
        r, phy_dev, _ = bash_roe(
            "bridge fdb show | grep -i %s | grep self | awk '{print $3}'" % inner_mac
        )
        if r != 0 or not phy_dev.strip():
            return
        phy_dev = phy_dev.strip().split("\n")[0]
        iproute.del_fdb_entry(phy_dev, inner_mac)

    @staticmethod
    @bash.in_bash
    def _cleanup_legacy_ipv6_in_shared_gw_chain(nic_name):
        shared_chain = 'eip-%s-gw' % nic_name
        eb_cmd = EBTABLES_CMD
        if bash_r('%s -t nat -L %s >/dev/null 2>&1' % (eb_cmd, shared_chain)) != 0:
            return
        # Remove only the legacy unqualified jump; preserve IPv4 '-p ARP -i <nic> -j <chain>'.
        bash_r('%s -t nat -D PREROUTING -i %s -j %s' % (eb_cmd, nic_name, shared_chain))
        out = bash_o('%s -t nat -L %s --Lx 2>/dev/null' % (eb_cmd, shared_chain))
        prefix = '-A %s ' % shared_chain
        remaining = 0
        for line in out.splitlines():
            line = line.strip()
            if prefix not in line:
                continue
            rule_part = line.split(prefix, 1)[1].strip()
            tokens = rule_part.split()
            if '-p' in tokens and tokens[tokens.index('-p') + 1:tokens.index('-p') + 2] in (['IPv6'], ['0x86dd'], ['0x86DD']):
                bash_r('%s -t nat -D %s %s' % (eb_cmd, shared_chain, rule_part))
            else:
                remaining += 1
        if remaining == 0:
            bash_r('%s -t nat -X %s' % (eb_cmd, shared_chain))

    @staticmethod
    def _is_ebtables_chain_hooked(chain_name, ebtables_nat_output):
        if not ebtables_nat_output:
            return False
        escaped = re.escape(chain_name)
        has_chain = re.search(
            r'(?m)^Bridge chain:\s+%s,' % escaped, ebtables_nat_output
        ) is not None
        has_jump = re.search(
            r'(?m)-j\s+%s(?:\s|$)' % escaped, ebtables_nat_output
        ) is not None
        return has_chain and has_jump

    def _has_expected_ebtables_rules(
            self, eip, pub_odev, pri_odev, ebtables_nat_output):
        nic_name = eip.nicName
        if int(getattr(eip, 'ipVersion', 4)) == 4:
            required_chain_groups = [
                ("eip-%s-gw" % nic_name, "%s-gw" % nic_name),
                ("eip-%s-gw" % pri_odev, "%s-gw" % pri_odev),
                ("eip-%s-arp" % pri_odev, "%s-arp" % pri_odev),
                ("eip-%s-arp" % pub_odev, "%s-arp" % pub_odev),
                ("eip-%s-arp" % nic_name, "%s-arp" % nic_name),
            ]
        else:
            required_chain_groups = [
                ("eip-%s-gw6" % nic_name,),
            ]
        return all(
            any(
                self._is_ebtables_chain_hooked(chain, ebtables_nat_output)
                for chain in group
            )
            for group in required_chain_groups
        )

    @staticmethod
    def _has_expected_fdb_entry(pri_mac, physical_nic, fdb_output):
        if not fdb_output:
            return False
        target_mac = pri_mac.strip().lower()
        target_nic = physical_nic.strip()
        for line in fdb_output.splitlines():
            tokens = line.strip().split()
            if not tokens or tokens[0].lower() != target_mac:
                continue
            if "self" not in tokens:
                continue
            for idx, token in enumerate(tokens[:-1]):
                if token == "dev" and tokens[idx + 1] == target_nic:
                    return True
        return False

    @staticmethod
    def _normalize_ip_for_iptables(address, ip_version):
        if not address:
            return ""
        try:
            return str(netaddr.IPAddress(address, ip_version))
        except Exception:
            return str(address).strip()

    def _has_expected_namespace_rules(self, eip, eip_suffix, ns_rules_output):
        if not ns_rules_output:
            return False
        ip_version = int(getattr(eip, 'ipVersion', 4))
        raw_vip = (getattr(eip, 'vip', None) or '').strip()
        raw_nic_ip = (getattr(eip, 'nicIp', None) or '').strip()
        if not raw_vip or not raw_nic_ip:
            return False
        vip = self._normalize_ip_for_iptables(raw_vip, ip_version)
        nic_ip = self._normalize_ip_for_iptables(raw_nic_ip, ip_version)
        pub_idev = "%s_ei" % eip_suffix
        pri_idev = "%s_i" % eip_suffix
        if ip_version == 4:
            host_prefix = 32
            dnat_chain = "DNAT-%s" % raw_vip
            snat_chain = "SNAT-%s" % raw_vip
            fwd_chain = "FWD-%s" % raw_vip
        else:
            host_prefix = 128
            dnat_chain = "EIP6-DNAT-%s" % eip_suffix
            snat_chain = "EIP6-SNAT-%s" % eip_suffix
            fwd_chain = "EIP6-FWD-%s" % eip_suffix
        required_rules = (
            "PREROUTING -d %s/%d -j %s" % (vip, host_prefix, dnat_chain),
            "%s -j DNAT --to-destination %s" % (dnat_chain, nic_ip),
            "POSTROUTING -s %s/%d -j %s" % (nic_ip, host_prefix, snat_chain),
            "%s -j SNAT --to-source %s" % (snat_chain, vip),
            "FORWARD -i %s -o %s -j %s" % (pri_idev, pub_idev, fwd_chain),
            "FORWARD -i %s -o %s -j %s" % (pub_idev, pri_idev, fwd_chain),
            "%s -j ACCEPT" % fwd_chain,
        )
        return all(
            re.search(r'(?m)^-A\s+%s(?:\s|$)' % re.escape(rule), ns_rules_output)
            is not None
            for rule in required_rules
        )

    def is_eip_present(
            self, eip, existing_netns, ebtables_nat_output=None,
            fdb_output=None, ns_rules_output=None):
        ns_name = self.generate_namespace_name(eip.publicBridgeName, eip.vip)
        if ns_name not in existing_netns:
            return False
        eip_suffix = eip.eipUuid[-9:]
        pub_odev = "%s_eo" % eip_suffix
        pri_odev = "%s_o" % eip_suffix
        if (not linux.is_network_device_up(pub_odev) or
                not linux.is_network_device_up(pri_odev)):
            return False
        netns = iproute.IpNetnsShell(ns_name)
        pub_mac = netns.get_mac("%s_ei" % eip_suffix)
        pri_mac = netns.get_mac("%s_i" % eip_suffix)
        if pub_mac is None or pri_mac is None:
            return False
        if ebtables_nat_output is None:
            r, ebtables_nat_output = bash_ro(get_ebtables_cmd() + ' -t nat -L')
            if r != 0:
                return False
        if not self._has_expected_ebtables_rules(
                eip, pub_odev, pri_odev, ebtables_nat_output):
            return False
        if getattr(eip, 'addfdb', False) and getattr(eip, 'physicalNic', None):
            if fdb_output is None:
                r, fdb_output, _ = bash_roe('bridge fdb show')
                if r != 0:
                    return False
            if not self._has_expected_fdb_entry(
                    pri_mac, eip.physicalNic, fdb_output):
                return False
        if ns_rules_output is None:
            save_cmd = (
                'iptables-save'
                if int(getattr(eip, 'ipVersion', 4)) == 4
                else 'ip6tables-save'
            )
            r, ns_rules_output = bash_ro('ip netns exec %s %s' % (ns_name, save_cmd))
            if r != 0:
                return False
        if not self._has_expected_namespace_rules(
                eip, eip_suffix, ns_rules_output):
            return False
        return True

    @bash.in_bash
    @lock.file_lock('/run/xtables.lock')
    def apply_eip(self, eip, active=True):
        dev_base_name = eip.nicName.replace('vnic', '', 1)
        dev_base_name = dev_base_name.replace(".", "_")
        PUB_BR = eip.publicBridgeName
        EIP_UUID = eip.eipUuid[-9:]

        OLD_PUB_ODEVS = ["%s_eo" % dev_base_name, "%s_eo_%s" % (dev_base_name, EIP_UUID)]
        OLD_PUB_IDEVS = ["%s_ei" % dev_base_name, "%s_ei_%s" % (dev_base_name, EIP_UUID)]
        OLD_PRI_ODEVS = ["%s_o" % dev_base_name, "%s_o_%s" % (dev_base_name, EIP_UUID)]
        OLD_PRI_IDEVS = ["%s_i" % dev_base_name, "%s_i_%s" % (dev_base_name, EIP_UUID)]

        PUB_ODEV = "%s_eo" % (EIP_UUID)
        PUB_IDEV = "%s_ei" % (EIP_UUID)
        PRI_ODEV = "%s_o" % (EIP_UUID)
        PRI_IDEV = "%s_i" % (EIP_UUID)

        PRI_BR= eip.vmBridgeName
        VIP= eip.vip
        VIP_NETMASK= eip.vipNetmask
        VIP_GW= eip.vipGateway
        NIC_NAME= eip.nicName
        NIC_GATEWAY= eip.nicGateway
        NIC_NETMASK= eip.nicNetmask
        NIC_PREFIXLEN = eip.nicPrefixLen
        NIC_IP= eip.nicIp
        NIC_MAC= eip.nicMac
        NIC_MAC_IN_EBTALES = ip.removeZeroFromMacAddress(NIC_MAC)
        NS_NAME = "%s_%s" % (eip.publicBridgeName, eip.vip.replace(".", "_"))
        ADDFDB = eip.addfdb
        PRINIC = eip.physicalNic

        EBTABLE_CHAIN_NAME= eip.vmBridgeName

        if int(eip.ipVersion) == 4:
            EIP_DESC = "eip:%s,eip_addr:%s,vnic:%s,vnic_ip:%s,vm:%s,vip:%s" % (eip.eipUuid, VIP, eip.nicName, NIC_IP, eip.vmUuid, eip.vipUuid)
        else:
            vip_tag = self._ipv6address2tag(VIP)
            nic_tag = self._ipv6address2tag(NIC_IP)
            EIP_DESC = "eip:%s,eip_addr:%s,vnic:%s,vnic_ip:%s,vm:%s,vip:%s" % (eip.eipUuid, vip_tag, eip.nicName, nic_tag, eip.vmUuid, eip.vipUuid)

        NS = "ip netns exec {{NS_NAME}}"

        def add_bridge_fdb_entry_for_pri_idev():
            if not ADDFDB or not PRINIC:
                return

            # get mac address of inner dev
            try:
                INNER_MAC = iproute.IpNetnsShell(NS_NAME).get_mac(PRI_IDEV)
            except:
                logger.error("cannot get mac address of " + PRI_IDEV)
                return

            # add bridge fdb entry for PRI_IDEV
            iproute.add_fdb_entry(PRINIC, INNER_MAC)

        # in case the namespace deleted and the orphan outer link leaves in the system,
        # deleting the orphan link and recreate it
        def delete_orphan_outer_dev(inner_dev, outer_dev):
            mac = iproute.IpNetnsShell(NS_NAME).get_mac(inner_dev)
            if mac is None:
                iproute.delete_link_no_error(outer_dev)

        def create_dev_if_needed(outer_dev, outer_dev_desc, inner_dev, inner_dev_desc,
                                 link_up=True):
            if not linux.is_network_device_existing(outer_dev):
                iproute.add_link(outer_dev, 'veth', peer=inner_dev)
                iproute.set_link_attribute(outer_dev, alias=outer_dev_desc)
                iproute.set_link_attribute(inner_dev, alias=inner_dev_desc)
                iproute.set_link_attribute(outer_dev, mtu=linux.MAX_MTU_OF_VNIC)
                iproute.set_link_attribute(inner_dev, mtu=linux.MAX_MTU_OF_VNIC)

            if link_up:
                iproute.set_link_up(outer_dev)

        @bash.in_bash
        def add_dev_to_br_if_needed(bridge, device):
            if bash_r('brctl show {{bridge}} | grep -w {{device}} > /dev/null') != 0:
                bash_errorout('brctl addif {{bridge}} {{device}}')

        def add_dev_namespace_if_needed(device, namespace):
            mac = iproute.IpNetnsShell(namespace).get_mac(device)
            if mac is None:
                iproute.IpNetnsShell(namespace).add_link(device)


        @bash.in_bash
        def set_ip_to_idev_if_needed(device, ipCmd, ip, prefix):
            str = 'eval {{NS}} {{cmd}} addr show {{device}} | grep -w {{ip}} > /dev/null'
            if bash_r('eval {{NS}} {{ipCmd}} addr show {{device}} | grep -w {{ip}} > /dev/null') != 0:
                bash_errorout('eval {{NS}} {{ipCmd}} addr flush dev {{device}}')
                bash_errorout('eval {{NS}} {{ipCmd}} addr add {{ip}}/{{prefix}} dev {{device}}')

            iproute.IpNetnsShell(NS_NAME).set_link_up(device)

        @bash.in_bash
        def create_iptable_rule_if_needed(iptableCmd, table, rule, at_head=False):
            if bash_r("eval {{NS}} {{iptableCmd}}-save | grep -- '{{rule}}' > /dev/null") != 0:
                if at_head:
                    bash_errorout('eval {{NS}} {{iptableCmd}} -w {{table}} -I {{rule}}')
                else:
                    bash_errorout('eval {{NS}} {{iptableCmd}} -w {{table}} -A {{rule}}')

        @bash.in_bash
        def create_ebtable_rule_if_needed(table, chain, rule, at_head=False):
            if bash_r(EBTABLES_CMD + " -t {{table}} -L {{chain}} | grep -- '{{rule}}' > /dev/null") != 0:
                if at_head:
                    bash_errorout(EBTABLES_CMD + ' -t {{table}} -I {{chain}} {{rule}}')
                else:
                    bash_errorout(EBTABLES_CMD + ' -t {{table}} -A {{chain}} {{rule}}')

        @bash.in_bash
        def ensure_ebtable_rule_at_head(table, chain, rule):
            if bash_r(EBTABLES_CMD + " -t {{table}} -L {{chain}} | awk -v rule='{{rule}}' '{gsub(/^[[:space:]]+|[[:space:]]+$/, \"\"); if ($0 == rule) found=1} END {exit !found}'") == 0:
                bash_errorout(EBTABLES_CMD + " -t {{table}} -D {{chain}} {{rule}}")
            bash_errorout(EBTABLES_CMD + ' -t {{table}} -I {{chain}} {{rule}}')

        @bash.in_bash
        def delete_ebtables_chain_if_exists(table, chain):
            """Delete a legacy ebtables chain: remove jump rules from built-in chains, flush and delete."""
            if bash_r(EBTABLES_CMD + ' -t {{table}} -L {{chain}} > /dev/null 2>&1') != 0:
                return
            for builtin_chain in ('PREROUTING', 'POSTROUTING'):
                rules_out = bash_o(
                    EBTABLES_CMD
                    + " -t {{table}} -L %s --Lx 2>/dev/null | awk -v target='{{chain}}' '{for (i=1; i<NF; i++) if ($i == \"-j\" && $(i+1) == target) {print; break}}'"
                    % builtin_chain
                ).strip()
                prefix = '-A %s ' % builtin_chain
                for line in rules_out.splitlines():
                    line = line.strip()
                    if prefix in line:
                        rule_part = line.split(prefix, 1)[1].strip()
                        bash_r(EBTABLES_CMD + ' -t {{table}} -D %s %s' % (builtin_chain, rule_part))
            bash_r(EBTABLES_CMD + ' -t {{table}} -F {{chain}}')
            bash_r(EBTABLES_CMD + ' -t {{table}} -X {{chain}}')

        @bash.in_bash
        def set_eip_rules():
            DNAT_NAME = "DNAT-{{VIP}}"
            if bash_r('eval {{NS}} iptables-save | grep -w ":{{DNAT_NAME}}" > /dev/null') != 0:
                bash_errorout('eval {{NS}} %s -t nat -N {{DNAT_NAME}}' % IPTABLES_CMD)

            create_iptable_rule_if_needed("iptables", "-t nat", 'PREROUTING -d {{VIP}}/32 -j {{DNAT_NAME}}')
            create_iptable_rule_if_needed("iptables", "-t nat", '{{DNAT_NAME}} -j DNAT --to-destination {{NIC_IP}}')

            FWD_NAME = "FWD-{{VIP}}"
            if bash_r('eval {{NS}} iptables-save | grep -w ":{{FWD_NAME}}" > /dev/null') != 0:
                bash_errorout('eval {{NS}} %s -N {{FWD_NAME}}' % IPTABLES_CMD)

            create_iptable_rule_if_needed("iptables", "-t filter", "FORWARD ! -d {{NIC_IP}}/32 -i {{PUB_IDEV}} -j REJECT --reject-with icmp-port-unreachable")
            create_iptable_rule_if_needed("iptables", "-t filter", "FORWARD -i {{PRI_IDEV}} -o {{PUB_IDEV}} -j {{FWD_NAME}}")
            create_iptable_rule_if_needed("iptables", "-t filter", "FORWARD -i {{PUB_IDEV}} -o {{PRI_IDEV}} -j {{FWD_NAME}}")
            create_iptable_rule_if_needed("iptables", "-t filter", "{{FWD_NAME}} -j ACCEPT")

            SNAT_NAME = "SNAT-{{VIP}}"
            if bash_r('eval {{NS}} iptables-save | grep -w ":{{SNAT_NAME}}" > /dev/null ') != 0:
                bash_errorout('eval {{NS}} %s -t nat -N {{SNAT_NAME}}' % IPTABLES_CMD)

            create_iptable_rule_if_needed("iptables", "-t nat", "POSTROUTING -s {{NIC_IP}}/32 -j {{SNAT_NAME}}")
            create_iptable_rule_if_needed("iptables", "-t nat", "{{SNAT_NAME}} -j SNAT --to-source {{VIP}}")

        @bash.in_bash
        def set_eip_rules_v6():
            DNAT_NAME = "EIP6-DNAT-{{EIP_UUID}}"
            if bash_r('eval {{NS}} ip6tables-save | grep -w ":{{DNAT_NAME}}" > /dev/null') != 0:
                bash_errorout('eval {{NS}} %s -t nat -N {{DNAT_NAME}}' % IP6TABLES_CMD)

            create_iptable_rule_if_needed("ip6tables", "-t nat", 'PREROUTING -d {{VIP}}/128 -j {{DNAT_NAME}}')
            create_iptable_rule_if_needed("ip6tables", "-t nat", '{{DNAT_NAME}} -j DNAT --to-destination {{NIC_IP}}')

            FWD_NAME = "EIP6-FWD-{{EIP_UUID}}"
            if bash_r('eval {{NS}} ip6tables-save | grep -w ":{{FWD_NAME}}" > /dev/null') != 0:
                bash_errorout('eval {{NS}} %s -N {{FWD_NAME}}' % IP6TABLES_CMD)

            create_iptable_rule_if_needed("ip6tables", "-t filter", "FORWARD ! -d {{NIC_IP}}/128 -i {{PUB_IDEV}} -j REJECT --reject-with icmp6-addr-unreachable")
            create_iptable_rule_if_needed("ip6tables", "-t filter", "FORWARD -i {{PRI_IDEV}} -o {{PUB_IDEV}} -j {{FWD_NAME}}")
            create_iptable_rule_if_needed("ip6tables", "-t filter", "FORWARD -i {{PUB_IDEV}} -o {{PRI_IDEV}} -j {{FWD_NAME}}")
            create_iptable_rule_if_needed("ip6tables", "-t filter", "{{FWD_NAME}} -j ACCEPT")

            SNAT_NAME = "EIP6-SNAT-{{EIP_UUID}}"
            if bash_r('eval {{NS}} ip6tables-save | grep -w ":{{SNAT_NAME}}" > /dev/null ') != 0:
                bash_errorout('eval {{NS}} %s -t nat -N {{SNAT_NAME}}' % IP6TABLES_CMD)

            create_iptable_rule_if_needed("ip6tables", "-t nat", "POSTROUTING -s {{NIC_IP}}/128 -j {{SNAT_NAME}}")
            create_iptable_rule_if_needed("ip6tables", "-t nat", "{{SNAT_NAME}} -j SNAT --to-source {{VIP}}")

        @bash.in_bash
        def set_default_route_if_needed(ipCmd):
            if bash_r('eval {{NS}} {{ipCmd}} route | grep -w default > /dev/null') != 0:
                bash_errorout('eval {{NS}} {{ipCmd}} route add default via {{VIP_GW}}')

        @bash.in_bash
        def set_gateway_arp_if_needed():
            CHAIN_NAME = "eip-{{NIC_NAME}}-gw"

            if bash_r(EBTABLES_CMD + ' -t nat -L {{CHAIN_NAME}} > /dev/null 2>&1') != 0:
                bash_errorout(EBTABLES_CMD + ' -t nat -N {{CHAIN_NAME}}')
            bash_errorout(EBTABLES_CMD + ' -t nat -P {{CHAIN_NAME}} RETURN')

            ensure_ebtable_rule_at_head('nat', 'PREROUTING', '-p ARP -i {{NIC_NAME}} -j {{CHAIN_NAME}}')
            GATEWAY_MAC = bash_o("eval {{NS}} ip link show {{PRI_IDEV}} | awk '/link\/ether/{print $2}'").strip()
            if not GATEWAY_MAC:
                raise Exception('cannot find the device[%s] in the namespace[%s]' % (PRI_IDEV, NS_NAME))

            GATEWAY_MAC = ip.removeZeroFromMacAddress(GATEWAY_MAC)
            create_ebtable_rule_if_needed('nat', CHAIN_NAME, "-p ARP --arp-op Request --arp-ip-dst {{NIC_GATEWAY}} -j arpreply --arpreply-mac {{GATEWAY_MAC}}")

            for BLOCK_DEV in [PRI_ODEV, PUB_ODEV]:
                BLOCK_CHAIN_NAME = 'eip-{{BLOCK_DEV}}-arp'
                if bash_r(EBTABLES_CMD + ' -t nat -L {{BLOCK_CHAIN_NAME}} > /dev/null 2>&1') != 0:
                    bash_errorout(EBTABLES_CMD + ' -t nat -N {{BLOCK_CHAIN_NAME}}')
                bash_errorout(EBTABLES_CMD + ' -t nat -P {{BLOCK_CHAIN_NAME}} RETURN')

                ensure_ebtable_rule_at_head('nat', 'POSTROUTING', "-p ARP -o {{BLOCK_DEV}} -j {{BLOCK_CHAIN_NAME}}")
                create_ebtable_rule_if_needed('nat', BLOCK_CHAIN_NAME, "-p ARP -o {{BLOCK_DEV}} --arp-op Request --arp-ip-dst {{NIC_GATEWAY}} --arp-mac-src ! {{NIC_MAC_IN_EBTALES}} -j DROP")

            BLOCK_CHAIN_NAME = 'eip-{{NIC_NAME}}-arp'
            if bash_r(EBTABLES_CMD + ' -t nat -L {{BLOCK_CHAIN_NAME}} > /dev/null 2>&1') != 0:
                bash_errorout(EBTABLES_CMD + ' -t nat -N {{BLOCK_CHAIN_NAME}}')
            bash_errorout(EBTABLES_CMD + ' -t nat -P {{BLOCK_CHAIN_NAME}} RETURN')

            ensure_ebtable_rule_at_head('nat', 'POSTROUTING', "-p ARP -o {{NIC_NAME}} -j {{BLOCK_CHAIN_NAME}}")
            create_ebtable_rule_if_needed('nat', BLOCK_CHAIN_NAME,
                                          "-p ARP -o {{NIC_NAME}} --arp-op Request --arp-ip-src {{NIC_GATEWAY}} --arp-mac-src ! {{GATEWAY_MAC}} -j DROP")
            create_ebtable_rule_if_needed('nat', BLOCK_CHAIN_NAME,
                                          "-p ARP -o {{NIC_NAME}} --arp-op Reply --arp-ip-src {{NIC_GATEWAY}} --arp-mac-src ! {{GATEWAY_MAC}} -j DROP")

            # cleanup legacy chain names (without eip- prefix)
            delete_ebtables_chain_if_exists('nat', '{{NIC_NAME}}-gw')
            for BLOCK_DEV in [PRI_ODEV, PUB_ODEV]:
                delete_ebtables_chain_if_exists('nat', '{{BLOCK_DEV}}-arp')
            delete_ebtables_chain_if_exists('nat', '{{NIC_NAME}}-arp')

        @bash.in_bash
        def set_gateway_arp_if_needed_v6():
            CHAIN_NAME = "eip-{{NIC_NAME}}-gw6"

            GATEWAY_MAC = bash_o("eval {{NS}} ip link show {{PRI_IDEV}} | awk '/link\/ether/{print $2}'").strip()
            if not GATEWAY_MAC:
                raise Exception('cannot find the device[%s] in the namespace[%s]' % (PRI_IDEV, NS_NAME))

            GATEWAY_MAC = ip.removeZeroFromMacAddress(GATEWAY_MAC)
            if bash_r(EBTABLES_CMD + ' -t nat -L {{CHAIN_NAME}} > /dev/null 2>&1') != 0:
                bash_errorout(EBTABLES_CMD + ' -t nat -N {{CHAIN_NAME}}')
            bash_errorout(EBTABLES_CMD + ' -t nat -P {{CHAIN_NAME}} RETURN')

            # this is hack method to direct ipv6 external traffic to this eip namespace
            create_ebtable_rule_if_needed('nat', CHAIN_NAME,
                                          "-p IPv6 --ip6-destination {{NIC_GATEWAY}}/{{NIC_PREFIXLEN}} -j ACCEPT")
            create_ebtable_rule_if_needed('nat', CHAIN_NAME,
                                          "-p IPv6 --ip6-destination fe80::/64 -j ACCEPT")
            create_ebtable_rule_if_needed('nat', CHAIN_NAME,
                                          "-p IPv6 --ip6-destination ff00::/8 -j ACCEPT")
            create_ebtable_rule_if_needed('nat', CHAIN_NAME,
                                          "-p IPv6 -j dnat --to-destination {{GATEWAY_MAC}}")
            ensure_ebtable_rule_at_head('nat', 'PREROUTING', '-p IPv6 -i {{NIC_NAME}} -j {{CHAIN_NAME}}')
            self._cleanup_legacy_ipv6_in_shared_gw_chain(NIC_NAME)
            # cleanup legacy chain name (without eip- prefix)
            delete_ebtables_chain_if_exists('nat', '{{NIC_NAME}}-gw')

        @bash.in_bash
        def enable_ipv6_forwarding():
            bash_r('eval {{NS}} sysctl -w net.ipv6.conf.all.forwarding=1')

        @bash.in_bash
        def create_perf_monitor():
            o = bash_o("eval {{NS}} ip -o -f inet addr show | awk '/scope global/ {print $4}'")
            cidr = None
            vnic_ip = netaddr.IPAddress(NIC_IP)
            for l in o.split('\n'):
                l = l.strip(' \t\n\r')
                if not l:
                    continue

                nw = netaddr.IPNetwork(l)
                if vnic_ip in nw:
                    cidr = nw.cidr
                    break

            if not cidr:
                raise Exception("cannot find CIDR of vnic ip[%s] in namespace %s" % (NIC_IP, NS_NAME))

            CHAIN_NAME = "vip-perf"
            bash_r("eval {{NS}} %s -N {{CHAIN_NAME}} > /dev/null" % IPTABLES_CMD)
            create_iptable_rule_if_needed("iptables", "-t filter", "FORWARD -s {{NIC_IP}}/32 ! -d {{cidr}} -j {{CHAIN_NAME}}", True)
            create_iptable_rule_if_needed("iptables", "-t filter", "FORWARD ! -s {{cidr}} -d {{NIC_IP}}/32 -j {{CHAIN_NAME}}", True)
            create_iptable_rule_if_needed("iptables", "-t filter", "{{CHAIN_NAME}} -s {{NIC_IP}}/32 -j RETURN")
            create_iptable_rule_if_needed("iptables", "-t filter", "{{CHAIN_NAME}} -d {{NIC_IP}}/32 -j RETURN")

        def create_ipv6_perf_monitor():
            o = bash_o("eval {{NS}} ip -o -f inet6 addr show | awk '/scope global/ {print $4}'")
            cidr = None
            vnic_ip = netaddr.IPAddress(NIC_IP, 6)
            for l in o.split('\n'):
                l = l.strip(' \t\n\r')
                if not l:
                    continue

                nw = netaddr.IPNetwork(l)
                if vnic_ip in nw:
                    cidr = nw.cidr
                    break

            if not cidr:
                raise Exception("cannot find CIDR of vnic ip[%s] in namespace %s" % (NIC_IP, NS_NAME))

            CHAIN_NAME = "vip-perf"
            bash_r("eval {{NS}} %s -N {{CHAIN_NAME}} > /dev/null" % IP6TABLES_CMD)
            create_iptable_rule_if_needed("ip6tables", "-t filter", "FORWARD -s {{NIC_IP}}/128 ! -d {{cidr}} -j {{CHAIN_NAME}}", True)
            create_iptable_rule_if_needed("ip6tables", "-t filter", "FORWARD ! -s {{cidr}} -d {{NIC_IP}}/128 -j {{CHAIN_NAME}}", True)
            create_iptable_rule_if_needed("ip6tables", "-t filter", "{{CHAIN_NAME}} -s {{NIC_IP}}/128 -j RETURN")
            create_iptable_rule_if_needed("ip6tables", "-t filter", "{{CHAIN_NAME}} -d {{NIC_IP}}/128 -j RETURN")

        @bash.in_bash
        def add_filter_to_prevent_namespace_arp_request():
            # add arp neighbor for private ip
            bash_r('ip netns exec {{NS_NAME}} ip neighbor del {{NIC_IP}} dev {{PRI_IDEV}}')
            bash_r('ip netns exec {{NS_NAME}} ip neighbor add {{NIC_IP}} lladdr {{NIC_MAC}} dev {{PRI_IDEV}}')

            # add ebtales to prevent eip namaespace send arp request
            PRI_ODEV_CHAIN = "eip-{{PRI_ODEV}}-gw"

            if bash_r(EBTABLES_CMD + ' -t nat -L {{PRI_ODEV_CHAIN}} > /dev/null 2>&1') != 0:
                bash_errorout(EBTABLES_CMD + ' -t nat -N {{PRI_ODEV_CHAIN}}')
            bash_errorout(EBTABLES_CMD + ' -t nat -P {{PRI_ODEV_CHAIN}} RETURN')

            create_ebtable_rule_if_needed('nat', 'PREROUTING', '-p ARP -i {{PRI_ODEV}} -j {{PRI_ODEV_CHAIN}}')
            create_ebtable_rule_if_needed('nat', PRI_ODEV_CHAIN,
                                          "-p ARP --arp-op Request --arp-ip-dst {{NIC_IP}} -j arpreply --arpreply-mac {{NIC_MAC_IN_EBTALES}}", True)
            create_ebtable_rule_if_needed('nat', PRI_ODEV_CHAIN, "-p ARP --arp-ip-src {{NIC_GATEWAY}} -j dnat --to-destination {{NIC_MAC}}")
            create_ebtable_rule_if_needed('nat', PRI_ODEV_CHAIN, "-p ARP -j DROP")

            # cleanup legacy chain name (without eip- prefix)
            OLD_PRI_ODEV_CHAIN = "{{PRI_ODEV}}-gw"
            delete_ebtables_chain_if_exists('nat', OLD_PRI_ODEV_CHAIN)

        newCreated = False

        netns = iproute.IpNetnsShell.list_netns()
        if NS_NAME not in netns:
            newCreated = True
            iproute.add_namespace(NS_NAME)

        if not active and linux.is_network_device_existing(PUB_ODEV):
            iproute.set_link_down(PUB_ODEV)

        # To be compatibled with old version
        for i in range(len(OLD_PUB_IDEVS)):
            delete_orphan_outer_dev(OLD_PUB_IDEVS[i], OLD_PUB_ODEVS[i])
            delete_orphan_outer_dev(OLD_PRI_IDEVS[i], OLD_PRI_ODEVS[i])

        delete_orphan_outer_dev(PUB_IDEV, PUB_ODEV)
        delete_orphan_outer_dev(PRI_IDEV, PRI_ODEV)

        create_dev_if_needed(PUB_ODEV, EIP_DESC, PUB_IDEV, EIP_DESC, active)
        create_dev_if_needed(PRI_ODEV, EIP_DESC, PRI_IDEV, EIP_DESC)

        if active:
            add_dev_to_br_if_needed(PUB_BR, PUB_ODEV)
        add_dev_to_br_if_needed(PRI_BR, PRI_ODEV)

        add_dev_namespace_if_needed(PUB_IDEV, NS_NAME)
        add_dev_namespace_if_needed(PRI_IDEV, NS_NAME)

        add_bridge_fdb_entry_for_pri_idev()

        if int(eip.ipVersion) == 4:
            iproute.IpNetnsShell(NS_NAME).set_link_up(PUB_IDEV)
            if active and newCreated and not eip.skipArpCheck:
                r, o = bash.bash_ro('eval {{NS}} arping -D -w 1 -c 3 -I {{PUB_IDEV}} {{VIP}}')
                if r != 0 and "Unicast reply from" in o:
                    raise Exception('there are duplicated public [ip:%s] on public network, output: %s' % (VIP, o))

            vipPrefixLen = linux.netmask_to_cidr(VIP_NETMASK)
            set_ip_to_idev_if_needed(PUB_IDEV, "ip", VIP, vipPrefixLen)
            nicPrefixLen = linux.netmask_to_cidr(NIC_NETMASK)
            set_ip_to_idev_if_needed(PRI_IDEV, "ip", NIC_GATEWAY, nicPrefixLen)
            add_filter_to_prevent_namespace_arp_request()

            if active:
                bash_r('eval {{NS}} arping -q -A -w 2 -c 3 -I {{PUB_IDEV}} {{VIP}} > /dev/null')
            set_gateway_arp_if_needed()
            # send gratuitous ARP to update VM's gateway MAC cache,
            # because the VM may have learned the physical gateway's MAC before EIP was applied
            if active:
                bash_r('eval {{NS}} arping -q -U -w 2 -c 3 -I {{PRI_IDEV}} {{NIC_GATEWAY}} > /dev/null')
            set_eip_rules()
            set_default_route_if_needed("ip")
            create_perf_monitor()
        else:
            set_ip_to_idev_if_needed(PUB_IDEV, "ip -6", VIP, eip.vipPrefixLen)
            set_ip_to_idev_if_needed(PRI_IDEV, "ip -6", NIC_GATEWAY, eip.nicPrefixLen)
            set_gateway_arp_if_needed_v6()
            set_eip_rules_v6()
            set_default_route_if_needed("ip -6")
            enable_ipv6_forwarding()
            create_ipv6_perf_monitor()

        if not active:
            iproute.set_link_down(PUB_ODEV)
            add_dev_to_br_if_needed(PUB_BR, PUB_ODEV)


def collect_vip_statistics():
    def create_metric(line, ip, vip_uuid, vnic_ip, metrics, version):
        pairs = line.split()
        pkts = pairs[0]
        bs = pairs[1]
        if version == 4:
            src = pairs[7]
            dst = pairs[8]
        else:
            src = pairs[6]
            dst = pairs[7]

        # out traffic
        if src.startswith(vnic_ip):
            g = metrics['zstack_vip_out_bytes']
            g.add_metric([vip_uuid], float(bs))

            g = metrics['zstack_vip_out_packages']
            g.add_metric([vip_uuid], float(pkts))
        # in traffic
        if dst.startswith(vnic_ip):
            g = metrics['zstack_vip_in_bytes']
            g.add_metric([vip_uuid], float(bs))

            g = metrics['zstack_vip_in_packages']
            g.add_metric([vip_uuid], float(pkts))

    def collect(ip, vip_uuid, vnic_ip, version, ns_name):
        if not ns_name:
            return []

        CHAIN_NAME = "vip-perf"
        if version == 4:
            o = bash_o("ip netns exec {{ns_name}} iptables -nvxL {{CHAIN_NAME}} | sed '1,2d'")
        else:
            o = bash_o("ip netns exec {{ns_name}} ip6tables -nvxL {{CHAIN_NAME}} | sed '1,2d'")

        for l in o.split('\n'):
            l = l.strip(' \t\r\n')
            if l:
                create_metric(l, ip, vip_uuid, vnic_ip, metrics, version)

    o = bash_o('ip -o -d link')
    words = o.split()
    eip_strings = [w for w in words if w.startswith('eip:')]

    ret = []
    eips = {}
    eip_cmd = Eip()

    for estr in eip_strings:
        ip, vip_uuid, vnic_ip, version, _, _, _ = eip_cmd.parse_eip_string(estr)
        if ip is None:
            logger.warn("no ip field found in %s" % estr)
            continue
        if vip_uuid is None:
            logger.warn("no vip field found in %s" % estr)
            continue
        if vnic_ip is None:
            logger.warn("no vnic_ip field found in %s" % estr)
            continue

        eips[ip] = (vip_uuid, vnic_ip, version)

    VIP_LABEL_NAME = 'VipUUID'
    metrics = {
        'zstack_vip_out_bytes': GaugeMetricFamily('zstack_vip_out_bytes', 'VIP outbound traffic in bytes', labels=[VIP_LABEL_NAME]),
        'zstack_vip_out_packages': GaugeMetricFamily('zstack_vip_out_packages', 'VIP outbound traffic packages', labels=[VIP_LABEL_NAME]),
        'zstack_vip_in_bytes': GaugeMetricFamily('zstack_vip_in_bytes', 'VIP inbound traffic in bytes', labels=[VIP_LABEL_NAME]),
        'zstack_vip_in_packages': GaugeMetricFamily('zstack_vip_in_packages', 'VIP inbound traffic packages', labels=[VIP_LABEL_NAME])
    }

    for ip, (vip_uuid, vnic_ip, version) in eips.items():
        ns_name = eip_cmd.find_namespace_name_by_ip(ip, version)
        collect(ip, vip_uuid, vnic_ip, version, ns_name)

    return metrics.values()


@lock.lock('eip')
def clean_eips_by_vms(vm_uuids):
    # type: (list[str]) -> None
    if len(vm_uuids) == 0:
        return

    vm_uuids = [u.replace('-', '') for u in vm_uuids]
    o = bash_o('ip -o -d link')
    words = o.split()
    eip_strings = [w for w in words if w.startswith('eip:')]
    # logger.debug('clean_eips_by_vms: ' + ','.join(vm_uuids) + ','.join(eip_strings))

    eips = {}
    eip = Eip()

    for estr in eip_strings:
        vip, _, vnic_ip, version, vm_uuid, eip_uuid, vnic_name = eip.parse_eip_string(estr)
        # logger.debug('parse_eip_string: {} {} {} {} {} {}'.format(vip, vnic_ip, version, vm_uuid, eip_uuid, vnic_name))

        if vm_uuid not in vm_uuids:
            continue
        if vip is None:
            logger.warn("no ip field found in %s" % estr)
            continue
        if vnic_name is None:
            logger.warn("no nic name field found in %s" % estr)
            continue
        if eip_uuid is None:
            logger.warn("no eip_uuid field found in %s" % estr)
            continue
        ns_name = eip.find_namespace_name_by_ip(vip, version)
        eips[vm_uuid] = (eip_uuid, ns_name, vnic_name, version)

    logger.debug('clean_eips_by_vms eips: ' + ','.join(eips))

    for vm_uuid, (eip_uuid, ns_name, nic_name, version) in eips.items():
        eip.delete_eip_with_ns(ns_name, eip_uuid, version, nic_name)


kvmagent.register_prometheus_collector(collect_vip_statistics)
kvmagent.register_ha_cleanup_handler(clean_eips_by_vms)


class DEip(kvmagent.KvmAgent):
    APPLY_EIP_PATH = "/flatnetworkprovider/eip/apply"
    DELETE_EIP_PATH = "/flatnetworkprovider/eip/delete"
    BATCH_APPLY_EIP_PATH = "/flatnetworkprovider/eip/batchapply"
    BATCH_DELETE_EIP_PATH = "/flatnetworkprovider/eip/batchdelete"
    BATCH_PREPARE_EIP_PATH = "/flatnetworkprovider/eip/batchprepare"
    BATCH_ENABLE_EIP_PATH = "/flatnetworkprovider/eip/batchenable"
    SYNC_EIP_PATH = "/flatnetworkprovider/eip/sync"
    DEFAULT_SYNC_GRACE_SECONDS = 30

    def __init__(self):
        super(DEip, self).__init__()
        self._recent_applied_eips = {}

    @staticmethod
    def _normalize_uuid(uuid_str):
        return uuid_str.replace('-', '') if uuid_str else uuid_str

    def start(self):
        http_server = kvmagent.get_http_server()

        http_server.register_async_uri(self.APPLY_EIP_PATH, self.apply_eip)
        http_server.register_async_uri(self.BATCH_APPLY_EIP_PATH, self.apply_eips)
        http_server.register_async_uri(self.DELETE_EIP_PATH, self.delete_eip)
        http_server.register_async_uri(self.BATCH_DELETE_EIP_PATH, self.delete_eips)
        http_server.register_async_uri(self.BATCH_PREPARE_EIP_PATH, self.prepare_eips)
        http_server.register_async_uri(self.BATCH_ENABLE_EIP_PATH, self.enable_eips)
        http_server.register_async_uri(self.SYNC_EIP_PATH, self.sync_eips)
        self._register_vm_lifecycle_hook()

    def stop(self):
        pass

    @kvmagent.replyerror
    def apply_eip(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._apply_eips([cmd.eip])
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def apply_eips(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._apply_eips(cmd.eips)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def prepare_eips(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._prepare_eips(cmd.eips)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def enable_eips(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._set_eips_public_interface_state(cmd.eips, True)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def delete_eips(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._delete_eips(cmd.eips)
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def delete_eip(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        self._delete_eips([cmd.eip])
        return jsonobject.dumps(AgentRsp())

    @kvmagent.replyerror
    def sync_eips(self, req):
        cmd = jsonobject.loads(req[http.REQUEST_BODY])
        expected_eips = cmd.eips or []
        in_flight_eip_uuids = cmd.inFlightEipUuids or []
        grace_seconds = (
            self.DEFAULT_SYNC_GRACE_SECONDS
            if getattr(cmd, 'graceSeconds', None) is None
            else int(cmd.graceSeconds)
        )
        rsp = SyncEipRsp()
        applied_vip_uuids, errors = self._sync_eips(
            expected_eips, in_flight_eip_uuids, grace_seconds
        )
        rsp.appliedVipUuids = applied_vip_uuids
        if errors:
            rsp.success = False
            rsp.error = "; ".join(errors)
        return jsonobject.dumps(rsp)

    def _mark_recent_applied(self, eip_uuids):
        now = time.monotonic()
        for eip_uuid in eip_uuids:
            norm_uuid = self._normalize_uuid(eip_uuid)
            if norm_uuid:
                self._recent_applied_eips[norm_uuid] = now

    @lock.lock('eip')
    def _delete_eips(self, eips):
        eip_cmd = Eip()
        for eip in eips:
            self._recent_applied_eips.pop(self._normalize_uuid(eip.eipUuid), None)
            eip_cmd.delete_eip(eip)

    @lock.lock('eip')
    def _apply_eips(self, eips):
        eip_cmd = Eip()
        succeeded_uuids = []
        try:
            for eip in eips:
                norm_uuid = self._normalize_uuid(eip.eipUuid)
                try:
                    eip_cmd.apply_eip(eip)
                except Exception:
                    self._recent_applied_eips.pop(norm_uuid, None)
                    raise
                self._recent_applied_eips[norm_uuid] = time.monotonic()
                succeeded_uuids.append(norm_uuid)
        finally:
            if succeeded_uuids:
                self._mark_recent_applied(succeeded_uuids)

    @lock.lock('eip')
    def _prepare_eips(self, eips):
        eip_cmd = Eip()
        succeeded_uuids = []
        try:
            for eip in eips:
                norm_uuid = self._normalize_uuid(eip.eipUuid)
                try:
                    eip_cmd.apply_eip(eip, False)
                except Exception:
                    self._recent_applied_eips.pop(norm_uuid, None)
                    raise
                self._recent_applied_eips[norm_uuid] = time.monotonic()
                succeeded_uuids.append(norm_uuid)
        finally:
            if succeeded_uuids:
                self._mark_recent_applied(succeeded_uuids)

    @lock.lock('eip')
    def _sync_eips(self, expected_eips, in_flight_eip_uuids, grace_seconds):
        now = time.monotonic()
        retention = max(grace_seconds, self.DEFAULT_SYNC_GRACE_SECONDS)
        self._recent_applied_eips = {
            uuid: applied_at
            for uuid, applied_at in self._recent_applied_eips.items()
            if (now - applied_at) < retention
        }

        expected_by_uuid = {
            self._normalize_uuid(eip.eipUuid): eip
            for eip in expected_eips
            if getattr(eip, 'eipUuid', None)
        }
        in_flight_uuids = {
            self._normalize_uuid(eip_uuid)
            for eip_uuid in in_flight_eip_uuids
            if eip_uuid
        }

        eip_cmd = Eip()
        expected_netns = {
            eip_cmd.generate_namespace_name(eip.publicBridgeName, eip.vip)
            for eip in expected_eips
            if getattr(eip, 'publicBridgeName', None) and getattr(eip, 'vip', None)
        }
        actual_eips = {}
        eip_strings = [w for w in bash_o('ip -o -d link').split() if w.startswith('eip:')]
        for estr in eip_strings:
            vip, _, _, version, _, eip_uuid, vnic_name = eip_cmd.parse_eip_string(estr)
            if not eip_uuid or not vip or not vnic_name:
                logger.warn("incomplete eip alias found during sync: %s" % estr)
                continue
            actual_eips[self._normalize_uuid(eip_uuid)] = (
                eip_uuid, vip, version, vnic_name
            )

        errors = []
        existing_netns = None
        for norm_uuid, (eip_uuid, vip, version, vnic_name) in list(actual_eips.items()):
            if norm_uuid in expected_by_uuid or norm_uuid in in_flight_uuids:
                continue
            applied_at = self._recent_applied_eips.get(norm_uuid)
            if applied_at is not None and (now - applied_at) < grace_seconds:
                continue
            try:
                if existing_netns is None:
                    existing_netns = set(iproute.IpNetnsShell.list_netns())
                matches = eip_cmd.find_matching_namespaces_by_ip(
                    vip, version, existing_netns
                )
                if len(matches) > 1:
                    logger.warn(
                        "skip cleaning orphan EIP[uuid:%s, vip:%s] during sync: "
                        "multiple namespaces matched %s" % (eip_uuid, vip, matches)
                    )
                    continue
                ns_name = matches[0] if matches else None
                if ns_name in expected_netns:
                    logger.warn(
                        "preserving active namespace[%s] while cleaning orphan "
                        "EIP[uuid:%s, vip:%s] during sync"
                        % (ns_name, eip_uuid, vip)
                    )
                    ns_name = None
                eip_cmd.delete_orphan_fdb_if_needed(ns_name, eip_uuid)
                eip_cmd.delete_eip_with_ns(ns_name, eip_uuid, version, vnic_name)
                if ns_name:
                    existing_netns.discard(ns_name)
                self._recent_applied_eips.pop(norm_uuid, None)
                logger.info(
                    "cleaned orphan EIP[uuid:%s, vip:%s, vnic:%s, ns:%s] during sync"
                    % (eip_uuid, vip, vnic_name, ns_name)
                )
            except Exception as err:
                logger.warn(
                    "failed to clean orphan EIP[uuid:%s, vip:%s] during sync: %s"
                    % (eip_uuid, vip, err)
                )
                errors.append(str(err))

        applied_vip_uuids = []
        if expected_eips:
            existing_netns = set(iproute.IpNetnsShell.list_netns())
            r_nat, nat_out = bash_ro(get_ebtables_cmd() + ' -t nat -L')
            ebtables_nat_output = nat_out if r_nat == 0 else ""
            fdb_output = None
            if any(getattr(e, 'addfdb', False) and getattr(e, 'physicalNic', None)
                   for e in expected_eips):
                r_fdb, fdb_out, _ = bash_roe('bridge fdb show')
                fdb_output = fdb_out if r_fdb == 0 else ""
            reapplied_uuids = []
            try:
                for eip in expected_eips:
                    norm_uuid = self._normalize_uuid(eip.eipUuid)
                    try:
                        if eip_cmd.is_eip_present(
                                eip, existing_netns, ebtables_nat_output, fdb_output):
                            continue
                        logger.info(
                            "re-applying missing EIP[uuid:%s, vip:%s, vm:%s] during sync"
                            % (eip.eipUuid, eip.vip, eip.vmUuid)
                        )
                        eip_cmd.apply_eip(eip)
                        self._recent_applied_eips[norm_uuid] = time.monotonic()
                        reapplied_uuids.append(norm_uuid)
                        if getattr(eip, 'vipUuid', None):
                            applied_vip_uuids.append(eip.vipUuid)
                        existing_netns.add(
                            eip_cmd.generate_namespace_name(
                                eip.publicBridgeName, eip.vip
                            )
                        )
                    except Exception as err:
                        self._recent_applied_eips.pop(norm_uuid, None)
                        logger.warn(
                            "failed to apply missing EIP[uuid:%s, vip:%s] during sync: %s"
                            % (eip.eipUuid, eip.vip, err)
                        )
                        errors.append(str(err))
            finally:
                if reapplied_uuids:
                    self._mark_recent_applied(reapplied_uuids)

        return applied_vip_uuids, errors

    def _announce_public_interfaces(self, eip_cmd, announcements):
        failures = []

        @thread.AsyncThread
        def announce(args):
            try:
                eip_cmd.announce_public_interface(*args)
            except Exception as error:
                failures.append(error)

        threads = [announce(announcement) for announcement in announcements]
        for worker in threads:
            worker.join()

        if failures:
            raise failures[0]

    def _return_eips_to_passive(self, eip_cmd, eips):
        with lock.NamedLock('eip'):
            for eip in eips:
                self._recent_applied_eips.pop(
                    self._normalize_uuid(eip.eipUuid), None
                )
                try:
                    eip_cmd.set_eip_public_interface_state(
                        eip, False, announce=False)
                except Exception as error:
                    logger.warn(
                        "failed to return EIP[%s] to passive: %s" %
                        (eip.eipUuid, error)
                    )

    def _return_public_interfaces_to_passive(self, eip_cmd, interfaces):
        with lock.NamedLock('eip'):
            for ns_name, eip_uuid, vip, version in interfaces:
                self._recent_applied_eips.pop(
                    self._normalize_uuid(eip_uuid), None
                )
                try:
                    eip_cmd.set_public_interface_state(
                        ns_name, eip_uuid, vip, version, False, False,
                        announce=False,
                    )
                except Exception as error:
                    logger.warn(
                        "failed to return EIP[%s] public interface to passive: %s" %
                        (eip_uuid, error)
                    )

    def _set_eips_public_interface_state(self, eips, active):
        eip_cmd = Eip()
        switched_eips = []
        try:
            with lock.NamedLock('eip'):
                for eip in eips:
                    if active:
                        switched_eips.append(eip)
                    switched = eip_cmd.set_eip_public_interface_state(
                        eip, active, announce=False)
                    if active:
                        if switched:
                            self._recent_applied_eips[
                                self._normalize_uuid(eip.eipUuid)
                            ] = time.monotonic()
                        else:
                            switched_eips.pop()
                if active and switched_eips:
                    self._mark_recent_applied([e.eipUuid for e in switched_eips])
        except Exception:
            if active:
                self._return_eips_to_passive(eip_cmd, switched_eips)
            raise

        if active:
            announcements = [
                (eip_cmd.generate_namespace_name(eip.publicBridgeName, eip.vip),
                 eip.eipUuid, eip.vip, eip.ipVersion)
                for eip in switched_eips
            ]
            try:
                self._announce_public_interfaces(eip_cmd, announcements)
            except Exception:
                self._return_eips_to_passive(eip_cmd, switched_eips)
                raise
            if switched_eips:
                with lock.NamedLock('eip'):
                    self._mark_recent_applied([e.eipUuid for e in switched_eips])

    def _register_vm_lifecycle_hook(self):
        import libvirt
        from kvmagent.plugins.vm_plugin import LibvirtAutoReconnect

        callbacks = LibvirtAutoReconnect.libvirt_event_callbacks.get(
            libvirt.VIR_DOMAIN_EVENT_ID_LIFECYCLE, []
        )
        if self._on_vm_lifecycle_event not in callbacks:
            LibvirtAutoReconnect.add_libvirt_callback(
                libvirt.VIR_DOMAIN_EVENT_ID_LIFECYCLE,
                self._on_vm_lifecycle_event,
            )

    def _on_vm_lifecycle_event(self, conn, dom, event, detail, opaque):
        import libvirt

        active = None
        if (event == libvirt.VIR_DOMAIN_EVENT_STOPPED and
                detail == libvirt.VIR_DOMAIN_EVENT_STOPPED_MIGRATED):
            active = False
        elif (event == libvirt.VIR_DOMAIN_EVENT_RESUMED and
              detail == libvirt.VIR_DOMAIN_EVENT_RESUMED_MIGRATED):
            active = True
        elif (event == libvirt.VIR_DOMAIN_EVENT_STARTED and
              detail == libvirt.VIR_DOMAIN_EVENT_STARTED_MIGRATED and
              dom.state()[0] == libvirt.VIR_DOMAIN_RUNNING):
            active = True

        if active is None:
            return

        thread.ThreadFacade.run_in_thread(
            self._set_eips_public_interface_state_by_vm_uuid,
            (dom.name(), active),
        )

    def _set_eips_public_interface_state_by_vm_uuid(self, vm_uuid, active):
        eip_cmd = Eip()
        normalized_vm_uuid = vm_uuid.replace('-', '')
        aliases = [word for word in bash_o('ip -o -d link').split() if word.startswith('eip:')]
        handled_eips = set()

        switched_interfaces = []
        try:
            with lock.NamedLock('eip'):
                for alias in aliases:
                    vip, _, _, version, alias_vm_uuid, eip_uuid, _ = \
                        eip_cmd.parse_eip_string(alias)
                    if not alias_vm_uuid or alias_vm_uuid.replace('-', '') != normalized_vm_uuid:
                        continue
                    if not vip or not eip_uuid or (eip_uuid, vip) in handled_eips:
                        continue

                    ns_name = eip_cmd.find_namespace_name_by_ip(vip, version)
                    if not ns_name:
                        continue

                    handled_eips.add((eip_uuid, vip))
                    interface = (ns_name, eip_uuid, vip, version)
                    if active:
                        switched_interfaces.append(interface)
                    switched = eip_cmd.set_public_interface_state(
                        ns_name,
                        eip_uuid,
                        vip,
                        version,
                        active,
                        False,
                        announce=False,
                    )
                    if active:
                        if switched:
                            self._recent_applied_eips[
                                self._normalize_uuid(eip_uuid)
                            ] = time.monotonic()
                        else:
                            switched_interfaces.pop()
                if active and switched_interfaces:
                    self._mark_recent_applied(
                        [iface[1] for iface in switched_interfaces]
                    )
        except Exception:
            if active:
                self._return_public_interfaces_to_passive(
                    eip_cmd, switched_interfaces)
            raise

        if active:
            try:
                self._announce_public_interfaces(eip_cmd, switched_interfaces)
            except Exception:
                self._return_public_interfaces_to_passive(
                    eip_cmd, switched_interfaces)
                raise
            if switched_interfaces:
                with lock.NamedLock('eip'):
                    self._mark_recent_applied(
                        [iface[1] for iface in switched_interfaces]
                    )
