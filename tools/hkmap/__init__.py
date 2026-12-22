"""hkmap: download and prepare map source data on the developer's own machine.

Open3Dhk (LandsD 3D models) are never committed: zips go to the raw dir (D:),
extracted and prepared files to the work dir (E:). Only small lock and region
files live in git (data/manifest/). Standard library only, Python 3.11+.
"""
