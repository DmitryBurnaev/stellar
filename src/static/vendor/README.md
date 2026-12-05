# Vendored UI assets

These files are served locally by Stellar and are included in the Docker image.
The Tabler, Tabler Icons, Font Awesome, jQuery, Select2, flatpickr and SQLAdmin
assets were copied from the installed `sqladmin==0.32.0` distribution. The
upstream license and version notices are retained in the files. Bootstrap
5.3.8's bundle (including Popper) and Font Awesome Free 7.2.0's missing v4
compatibility font were obtained from the corresponding npm distributions.
htmx 2.0.8 was copied from the local podcast-app project (MIT license).

When upgrading SQLAdmin, review and update this directory alongside its pinned
version; copying the package's assets blindly can change the versions here.
Tabler, Bootstrap, jQuery, Select2 and flatpickr are MIT licensed. Font Awesome
Free uses MIT for code, SIL OFL 1.1 for fonts, and CC BY 4.0 for icons.
