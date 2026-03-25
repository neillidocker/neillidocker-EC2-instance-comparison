# EC2 Instance Type/Price Comparison

Compare EC2 instance type availability and On-Demand pricing between AWS China Beijing (cn-north-1) and Ningxia (cn-northwest-1) regions.

## Features

- Fetches live pricing from the AWS China Price List Bulk API (no credentials needed)
- Identifies instance types unique to each region
- Shows side-by-side On-Demand Linux pricing in CNY
- Outputs to console, CSV, or HTML

## Requirements

- Python 3.10+

## Setup

```bash
pip install -r requirements.txt
```

## Usage

```bash
# Console output (default)
python compare_ec2_instances.py

# Export to CSV
python compare_ec2_instances.py -f csv -o ec2_comparison.csv

# Export to HTML
python compare_ec2_instances.py -f html -o ec2_comparison.html
```

