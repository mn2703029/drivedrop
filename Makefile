# SPDX-License-Identifier: GPL-3.0-or-later
.PHONY: test source rpm
test:
	PYTHONPATH="$(CURDIR)/packaging/linux/vendor" /usr/bin/python3 -B -s -m unittest discover -v
	desktop-file-validate *.desktop
source:
	packaging/source.sh
rpm:
	packaging/build-rpm.sh
