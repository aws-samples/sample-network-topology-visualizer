"""Register Service definitions by resource type in REGISTRY.

collect.py uses resource type keys to select listing and node-building
functions. Keep REGISTRY in SUPPORTED_RESOURCE_TYPES order.

This is seam 2 in docs/contract-seams.md. One collected resource type is one
file. Adding a type takes exactly three steps:

1. Create services/<type>.py with SERVICE = Service(spec=..., build=..., enrich=...).
2. Add one line to REGISTRY below.
3. Add the type to SUPPORTED_RESOURCE_TYPES in collect.py and to node_type and
   resource_type in schema/topology.schema.json (the contract comes first,
   invariant 3).

If step 3 is skipped, the type is silently never collected. The test
test_services.py::test_registry_types_are_supported_and_ordered turns that
silence into a failure.

The unit is the collected resource type, not the AWS service, because EC2
alone produces many types. Grouping by service would grow ec2.py back into the
600-line pile this seam was made to split. REGISTRY keys are types too, so the
key equals the module name, and test_registry_module_matches_type checks it.
"""

from __future__ import annotations

from . import (
    api_gateway,
    api_gateway_v2,
    auto_scaling_group,
    cloudfront,
    core_network,
    customer_gateway,
    direct_connect_connection,
    direct_connect_gateway,
    direct_connect_virtual_interface,
    ec2_instance,
    ec2_instance_connect_endpoint,
    ecs_service,
    eks_cluster,
    elastic_ip,
    elasticache_cluster,
    global_accelerator,
    internet_gateway,
    lambda_function,
    lattice_service,
    lattice_service_network,
    load_balancer,
    msk_cluster,
    nat_gateway,
    network_acl,
    network_firewall,
    opensearch_domain,
    rds_db_cluster,
    rds_db_instance,
    rds_db_proxy,
    route53_hosted_zone,
    route_table,
    sagemaker_domain,
    sagemaker_endpoint,
    sagemaker_notebook_instance,
    security_group,
    subnet,
    transit_gateway,
    transit_gateway_attachment,
    transit_gateway_route_table,
    vpc,
    vpc_endpoint,
    vpc_peering_connection,
    vpn_connection,
    vpn_gateway,
    waf_web_acl,
    waf_web_acl_global,
)
from .base import Service

# Keep the same order as SUPPORTED_RESOURCE_TYPES: types that can be a parent
# come first.
REGISTRY: dict[str, Service] = {
    "vpc": vpc.SERVICE,
    "subnet": subnet.SERVICE,
    "route_table": route_table.SERVICE,
    "internet_gateway": internet_gateway.SERVICE,
    "nat_gateway": nat_gateway.SERVICE,
    "transit_gateway": transit_gateway.SERVICE,
    "transit_gateway_attachment": transit_gateway_attachment.SERVICE,
    "vpc_peering_connection": vpc_peering_connection.SERVICE,
    "vpc_endpoint": vpc_endpoint.SERVICE,
    "security_group": security_group.SERVICE,
    "network_acl": network_acl.SERVICE,
    "load_balancer": load_balancer.SERVICE,
    # Direct Connect (ADR 0010). The connection is the parent of the VIF, so it
    # comes first.
    "direct_connect_connection": direct_connect_connection.SERVICE,
    "direct_connect_virtual_interface": direct_connect_virtual_interface.SERVICE,
    "direct_connect_gateway": direct_connect_gateway.SERVICE,
    "ec2_instance": ec2_instance.SERVICE,
    "auto_scaling_group": auto_scaling_group.SERVICE,
    "eks_cluster": eks_cluster.SERVICE,
    "network_firewall": network_firewall.SERVICE,
    # Second global type. Same convention as the DX gateway: GLOBAL in the region
    # slot of the id, region null, parent = account.
    "cloudfront": cloudfront.SERVICE,
    # Workloads and TGW route tables. The parent of a route table (the TGW) is
    # registered above.
    "transit_gateway_route_table": transit_gateway_route_table.SERVICE,
    "rds_db_instance": rds_db_instance.SERVICE,
    "ecs_service": ecs_service.SERVICE,
    "sagemaker_notebook_instance": sagemaker_notebook_instance.SERVICE,
    "sagemaker_domain": sagemaker_domain.SERVICE,
    "sagemaker_endpoint": sagemaker_endpoint.SERVICE,
    "ec2_instance_connect_endpoint": ec2_instance_connect_endpoint.SERVICE,
    # Site-to-Site VPN (2.6.0). The connection points at both gateways, so the
    # gateways come first.
    "vpn_gateway": vpn_gateway.SERVICE,
    "customer_gateway": customer_gateway.SERVICE,
    "vpn_connection": vpn_connection.SERVICE,
    # 2.8.0: a function attached to a VPC is placed in its subnet. Same id as the
    # derived node produced by load balancer target resolution.
    "lambda_function": lambda_function.SERVICE,
    # 2.8.0: third global type. Alias records point to LBs and CloudFront;
    # private zones link to VPCs.
    "route53_hosted_zone": route53_hosted_zone.SERVICE,
    # 2.9.0 (ADR 0013): services that use IPs inside a VPC. Their parents
    # (subnet, VPC) are registered above.
    "elasticache_cluster": elasticache_cluster.SERVICE,
    "rds_db_cluster": rds_db_cluster.SERVICE,
    "opensearch_domain": opensearch_domain.SERVICE,
    "msk_cluster": msk_cluster.SERVICE,
    # 2.10.0: Elastic IPs. The owner shows the EIP as a row in its info panel; an
    # EIP whose owner was not found gets the "!" marker at the bottom left; an
    # EIP with no association is not drawn (decided 2026-10-21).
    "elastic_ip": elastic_ip.SERVICE,
    # API Gateway REST (v1) and HTTP/WebSocket (v2) share one node type,
    # api_gateway. The list APIs differ, so there are two collected types and
    # an access denial shows up separately for each.
    "api_gateway": api_gateway.SERVICE,
    "api_gateway_v2": api_gateway_v2.SERVICE,
    # RDS proxy (VPC, spans subnets) -> DB instances and clusters.
    "rds_db_proxy": rds_db_proxy.SERVICE,
    # Fourth global type. The client is pinned to us-west-2 via Spec.region.
    "global_accelerator": global_accelerator.SERVICE,
    # 2.11.0: Cloud WAN core network (fifth global type, client pinned to
    # us-west-2), VPC Lattice service networks and services (regional).
    "core_network": core_network.SERVICE,
    "lattice_service_network": lattice_service_network.SERVICE,
    "lattice_service": lattice_service.SERVICE,
    # 2.12.0 (ADR 0014, decided 2026-10-23): WAF web ACLs. Regional scope, plus
    # the CloudFront scope as the sixth global type (client pinned to us-east-1).
    "waf_web_acl": waf_web_acl.SERVICE,
    "waf_web_acl_global": waf_web_acl_global.SERVICE,
}

__all__ = ["REGISTRY", "Service"]
