"""EC2 Region Price Comparison Tool.

Compares EC2 instance types and On-Demand pricing between
AWS China Beijing (cn-north-1) and Ningxia (cn-northwest-1) regions.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass

import requests


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------

@dataclass
class InstancePricing:
    instance_type: str       # e.g. "m5.xlarge"
    vcpu: str                # e.g. "4"
    memory: str              # e.g. "16 GiB"
    price_per_hour: float    # On-Demand hourly price in CNY
    currency: str = "CNY"


@dataclass
class PriceComparison:
    instance_type: str
    vcpu: str
    memory: str
    beijing_price: float     # CNY per hour
    ningxia_price: float     # CNY per hour
    price_diff: float        # beijing_price - ningxia_price
    diff_percent: float      # percentage difference


@dataclass
class ComparisonResult:
    only_in_beijing: list[InstancePricing]
    only_in_ningxia: list[InstancePricing]
    common: list[PriceComparison]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SIZE_ORDER = {
    "nano": 0, "micro": 1, "small": 2, "medium": 3,
    "large": 4, "xlarge": 5, "2xlarge": 6, "3xlarge": 7,
    "4xlarge": 8, "6xlarge": 9, "8xlarge": 10, "9xlarge": 11,
    "10xlarge": 12, "12xlarge": 13, "16xlarge": 14, "18xlarge": 15,
    "24xlarge": 16, "32xlarge": 17, "48xlarge": 18, "56xlarge": 19,
    "112xlarge": 20, "metal": 99,
}


def _instance_sort_key(instance_type: str) -> tuple[str, int, str]:
    """Sort key: (family, size_order, full_name)."""
    parts = instance_type.split(".", 1)
    family = parts[0] if parts else ""
    size = parts[1] if len(parts) > 1 else ""
    size_num = _SIZE_ORDER.get(size, 50)
    return (family, size_num, instance_type)


# ---------------------------------------------------------------------------
# PriceFetcher
# ---------------------------------------------------------------------------

class PriceFetcher:
    """Downloads pricing data from the AWS China Price List API."""

    BASE_URL = "https://pricing.cn-northwest-1.amazonaws.com.cn"
    TIMEOUT = 30

    def __init__(self) -> None:
        self._session = requests.Session()

    def fetch_offer_index(self) -> dict:
        """Fetch the top-level offer index to discover EC2 offer URLs."""
        url = f"{self.BASE_URL}/offers/v1.0/cn/index.json"
        resp = self._session.get(url, timeout=self.TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def fetch_region_offer(self, region_offer_url: str) -> dict:
        """Fetch the full EC2 offer JSON for a specific region."""
        resp = self._session.get(region_offer_url, timeout=120)
        resp.raise_for_status()
        return resp.json()

    def get_ec2_offers(self) -> tuple[dict, dict]:
        """Fetch EC2 offer data for both cn-north-1 and cn-northwest-1."""
        try:
            index = self.fetch_offer_index()
        except requests.ConnectionError as exc:
            raise ConnectionError(
                f"Unable to reach {self.BASE_URL}: {exc}"
            ) from exc

        try:
            ec2 = index["offers"]["AmazonEC2"]
            region_index_path = ec2["currentRegionIndexUrl"]
        except KeyError as exc:
            raise ValueError(
                f"Unexpected offer index structure — missing key: {exc}"
            ) from exc

        # Fetch the region index to get per-region offer URLs
        region_index_url = self.BASE_URL + region_index_path
        print(f"Fetching region index from {region_index_url} ...")
        resp = self._session.get(region_index_url, timeout=self.TIMEOUT)
        resp.raise_for_status()
        region_index = resp.json()

        try:
            regions = region_index["regions"]
            beijing_path = regions["cn-north-1"]["currentVersionUrl"]
            ningxia_path = regions["cn-northwest-1"]["currentVersionUrl"]
        except KeyError as exc:
            raise ValueError(
                f"Region not found in region index — missing key: {exc}"
            ) from exc

        beijing_url = self.BASE_URL + beijing_path
        ningxia_url = self.BASE_URL + ningxia_path

        print(f"Fetching Beijing pricing from {beijing_url} ...")
        beijing_json = self.fetch_region_offer(beijing_url)
        print(f"Fetching Ningxia pricing from {ningxia_url} ...")
        ningxia_json = self.fetch_region_offer(ningxia_url)

        return beijing_json, ningxia_json


# ---------------------------------------------------------------------------
# PriceParser
# ---------------------------------------------------------------------------

class PriceParser:
    """Parses raw offer JSON into structured instance pricing data."""

    @staticmethod
    def _is_linux_on_demand(product: dict) -> bool:
        """Check if a product entry is a Linux On-Demand EC2 instance."""
        if product.get("productFamily") != "Compute Instance":
            return False
        attrs = product.get("attributes", {})
        return (
            attrs.get("operatingSystem") == "Linux"
            and attrs.get("tenancy") == "Shared"
            and attrs.get("preInstalledSw") == "NA"
            and attrs.get("capacitystatus") == "Used"
        )

    @staticmethod
    def _extract_on_demand_price(sku: str, terms: dict) -> float | None:
        """Extract the On-Demand hourly price (CNY) for a given SKU."""
        sku_terms = terms.get("OnDemand", {}).get(sku, {})
        for term_data in sku_terms.values():
            for dimension in term_data.get("priceDimensions", {}).values():
                price_str = dimension.get("pricePerUnit", {}).get("CNY")
                if price_str is not None:
                    try:
                        return float(price_str)
                    except ValueError:
                        return None
        return None

    def parse_offer(self, offer_json: dict) -> dict[str, InstancePricing]:
        """Parse an EC2 offer JSON and extract Linux On-Demand pricing."""
        result: dict[str, InstancePricing] = {}
        products = offer_json.get("products", {})
        terms = offer_json.get("terms", {})

        for sku, product in products.items():
            if not self._is_linux_on_demand(product):
                continue

            attrs = product["attributes"]
            instance_type = attrs.get("instanceType", "")
            if not instance_type:
                continue

            price = self._extract_on_demand_price(sku, terms)
            if price is None:
                continue

            result[instance_type] = InstancePricing(
                instance_type=instance_type,
                vcpu=attrs.get("vcpu", "N/A"),
                memory=attrs.get("memory", "N/A"),
                price_per_hour=price,
            )

        return result


# ---------------------------------------------------------------------------
# RegionComparator
# ---------------------------------------------------------------------------

class RegionComparator:
    """Compares instance type sets and prices between two regions."""

    def compare(
        self,
        beijing: dict[str, InstancePricing],
        ningxia: dict[str, InstancePricing],
    ) -> ComparisonResult:
        beijing_keys = set(beijing)
        ningxia_keys = set(ningxia)

        only_beijing_keys = beijing_keys - ningxia_keys
        only_ningxia_keys = ningxia_keys - beijing_keys
        common_keys = beijing_keys & ningxia_keys

        only_in_beijing = sorted(
            [beijing[k] for k in only_beijing_keys],
            key=lambda x: _instance_sort_key(x.instance_type),
        )
        only_in_ningxia = sorted(
            [ningxia[k] for k in only_ningxia_keys],
            key=lambda x: _instance_sort_key(x.instance_type),
        )

        common: list[PriceComparison] = []
        for key in sorted(common_keys, key=_instance_sort_key):
            b = beijing[key]
            n = ningxia[key]
            diff = b.price_per_hour - n.price_per_hour
            pct = (diff / b.price_per_hour * 100) if b.price_per_hour > 0 else 0.0
            common.append(PriceComparison(
                instance_type=key,
                vcpu=b.vcpu,
                memory=b.memory,
                beijing_price=b.price_per_hour,
                ningxia_price=n.price_per_hour,
                price_diff=round(diff, 6),
                diff_percent=round(pct, 2),
            ))

        return ComparisonResult(
            only_in_beijing=only_in_beijing,
            only_in_ningxia=only_in_ningxia,
            common=common,
        )


# ---------------------------------------------------------------------------
# ReportFormatter
# ---------------------------------------------------------------------------

class ReportFormatter:
    """Formats comparison results for display."""

    # -- Console -----------------------------------------------------------

    def format_console(self, result: ComparisonResult) -> str:
        lines: list[str] = []

        # Beijing-only
        lines.append("\n=== EC2 Instance Types: Only in cn-north-1 (Beijing) ===")
        lines.append(f"{'Instance Type':<24}{'vCPU':<8}{'Memory':<14}{'Price (CNY/hr)':>14}")
        lines.append("-" * 60)
        for i in result.only_in_beijing:
            lines.append(f"{i.instance_type:<24}{i.vcpu:<8}{i.memory:<14}{i.price_per_hour:>14.6f}")

        # Ningxia-only
        lines.append("\n=== EC2 Instance Types: Only in cn-northwest-1 (Ningxia) ===")
        lines.append(f"{'Instance Type':<24}{'vCPU':<8}{'Memory':<14}{'Price (CNY/hr)':>14}")
        lines.append("-" * 60)
        for i in result.only_in_ningxia:
            lines.append(f"{i.instance_type:<24}{i.vcpu:<8}{i.memory:<14}{i.price_per_hour:>14.6f}")

        # Common comparison
        lines.append("\n=== EC2 On-Demand Price Comparison (Linux, CNY/hr) ===")
        lines.append(
            f"{'Instance Type':<24}{'vCPU':<8}{'Memory':<14}"
            f"{'Beijing':>12}{'Ningxia':>12}{'Diff':>12}{'Diff%':>10}"
        )
        lines.append("-" * 92)
        for c in result.common:
            sign = "+" if c.price_diff > 0 else ""
            lines.append(
                f"{c.instance_type:<24}{c.vcpu:<8}{c.memory:<14}"
                f"{c.beijing_price:>12.6f}{c.ningxia_price:>12.6f}"
                f"{sign}{c.price_diff:>11.6f}{sign}{c.diff_percent:>9.2f}%"
            )

        lines.append(
            f"\nSummary: {len(result.common)} common | "
            f"{len(result.only_in_beijing)} only Beijing | "
            f"{len(result.only_in_ningxia)} only Ningxia"
        )
        return "\n".join(lines)
    # -- CSV --------------------------------------------------------------

    def format_csv(self, result: ComparisonResult, path: str) -> None:
        """Export comparison result to CSV file."""
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)

            writer.writerow(["Section", "Instance Type", "vCPU", "Memory",
                             "Beijing (CNY/hr)", "Ningxia (CNY/hr)",
                             "Diff", "Diff%"])

            for i in result.only_in_beijing:
                writer.writerow(["Only Beijing", i.instance_type, i.vcpu,
                                 i.memory, f"{i.price_per_hour:.6f}", "", "", ""])

            for i in result.only_in_ningxia:
                writer.writerow(["Only Ningxia", i.instance_type, i.vcpu,
                                 i.memory, "", f"{i.price_per_hour:.6f}", "", ""])

            for c in result.common:
                writer.writerow(["Both", c.instance_type, c.vcpu, c.memory,
                                 f"{c.beijing_price:.6f}",
                                 f"{c.ningxia_price:.6f}",
                                 f"{c.price_diff:.6f}",
                                 f"{c.diff_percent:.2f}%"])

        print(f"CSV written to {path}")

    # -- HTML --------------------------------------------------------------

    def format_html(self, result: ComparisonResult, path: str) -> None:
        """Export comparison result to a self-contained HTML file."""
        parts: list[str] = []
        parts.append("<!DOCTYPE html>")
        parts.append("<html lang='en'><head><meta charset='UTF-8'>")
        parts.append("<title>EC2 Region Price Comparison</title>")
        parts.append("<style>")
        parts.append(
            "body{font-family:sans-serif;margin:2rem}"
            "table{border-collapse:collapse;width:100%;margin-bottom:2rem}"
            "th,td{border:1px solid #ddd;padding:.5rem;text-align:left}"
            "th{background:#f5f5f5}"
            "tr:nth-child(even){background:#fafafa}"
            ".cheaper{color:#2e7d32}"
            ".pricier{color:#c62828}"
            ".summary{font-weight:bold;margin:1rem 0}"
        )
        parts.append("</style></head><body>")
        parts.append("<h1>EC2 On-Demand Price Comparison (Linux, CNY/hr)</h1>")

        # Beijing-only
        parts.append("<h2>Only in cn-north-1 (Beijing)</h2>")
        parts.append(self._html_region_table(result.only_in_beijing))

        # Ningxia-only
        parts.append("<h2>Only in cn-northwest-1 (Ningxia)</h2>")
        parts.append(self._html_region_table(result.only_in_ningxia))

        # Common
        parts.append("<h2>Price Comparison (Both Regions)</h2>")
        parts.append(self._html_comparison_table(result.common))

        parts.append(
            f"<p class='summary'>Summary: {len(result.common)} common | "
            f"{len(result.only_in_beijing)} only Beijing | "
            f"{len(result.only_in_ningxia)} only Ningxia</p>"
        )
        parts.append("</body></html>")

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(parts))
        print(f"HTML written to {path}")

    @staticmethod
    def _html_region_table(items: list[InstancePricing]) -> str:
        rows = ["<table><tr><th>Instance Type</th><th>vCPU</th>"
                "<th>Memory</th><th>Price (CNY/hr)</th></tr>"]
        for i in items:
            rows.append(
                f"<tr><td>{i.instance_type}</td><td>{i.vcpu}</td>"
                f"<td>{i.memory}</td><td>{i.price_per_hour:.6f}</td></tr>"
            )
        if not items:
            rows.append("<tr><td colspan='4'>None</td></tr>")
        rows.append("</table>")
        return "\n".join(rows)

    @staticmethod
    def _html_comparison_table(items: list[PriceComparison]) -> str:
        rows = [
            "<table><tr><th>Instance Type</th><th>vCPU</th><th>Memory</th>"
            "<th>Beijing</th><th>Ningxia</th><th>Diff</th><th>Diff%</th></tr>"
        ]
        for c in items:
            css = "cheaper" if c.price_diff > 0 else ("pricier" if c.price_diff < 0 else "")
            sign = "+" if c.price_diff > 0 else ""
            rows.append(
                f"<tr><td>{c.instance_type}</td><td>{c.vcpu}</td>"
                f"<td>{c.memory}</td><td>{c.beijing_price:.6f}</td>"
                f"<td>{c.ningxia_price:.6f}</td>"
                f"<td class='{css}'>{sign}{c.price_diff:.6f}</td>"
                f"<td class='{css}'>{sign}{c.diff_percent:.2f}%</td></tr>"
            )
        rows.append("</table>")
        return "\n".join(rows)


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare EC2 instance types and On-Demand pricing "
                    "between AWS China Beijing and Ningxia regions."
    )
    parser.add_argument(
        "-f", "--format",
        choices=["console", "csv", "html"],
        default="console",
        help="Output format (default: console)",
    )
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="Output file path (required for csv/html formats)",
    )
    args = parser.parse_args()

    if args.format in ("csv", "html") and not args.output:
        parser.error(f"--output is required when using --format={args.format}")

    # Fetch
    fetcher = PriceFetcher()
    beijing_json, ningxia_json = fetcher.get_ec2_offers()

    # Parse
    price_parser = PriceParser()
    beijing_data = price_parser.parse_offer(beijing_json)
    ningxia_data = price_parser.parse_offer(ningxia_json)
    print(f"Parsed {len(beijing_data)} Beijing instance types, "
          f"{len(ningxia_data)} Ningxia instance types.")

    # Compare
    comparator = RegionComparator()
    result = comparator.compare(beijing_data, ningxia_data)

    # Format
    formatter = ReportFormatter()
    if args.format == "console":
        print(formatter.format_console(result))
    elif args.format == "csv":
        formatter.format_csv(result, args.output)
    elif args.format == "html":
        formatter.format_html(result, args.output)


if __name__ == "__main__":
    main()
