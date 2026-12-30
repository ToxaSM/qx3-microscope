Name:           qx3-microscope
Version:        1.3.0
Release:        1
Summary:        Intel Play QX3 microscope viewer for MOS 12
License:        LicenseRef-Unspecified
URL:            https://github.com/ToxaSM/qx3-microscope
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch
Requires:       python3
Requires:       tkinter3
Requires:       python3-pillow >= 9.1
Requires:       v4l-utils
Requires:       ffmpeg

%description
Live preview, lamp controls, PNG snapshots and AVI recording for the Intel Play QX3 USB
microscope. The camera button is available to the active desktop user.

%prep
%setup -q

%build

%install
install -Dm755 qx3_camera.py %{buildroot}%{_libexecdir}/%{name}/qx3_camera.py
install -Dm644 qx3-icon.png %{buildroot}%{_libexecdir}/%{name}/qx3-icon.png
install -d %{buildroot}%{_bindir}
ln -s %{_libexecdir}/%{name}/qx3_camera.py %{buildroot}%{_bindir}/qx3-camera
install -Dm644 packaging/qx3-microscope.desktop %{buildroot}%{_datadir}/applications/%{name}.desktop
install -Dm644 qx3-icon.png %{buildroot}%{_datadir}/icons/hicolor/256x256/apps/%{name}.png
install -Dm644 packaging/72-qx3-microscope.rules %{buildroot}/lib/udev/rules.d/72-qx3-microscope.rules

%post
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || :
fi

%postun
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || :
fi

%files
%doc README.md
%dir %{_libexecdir}/%{name}
%{_libexecdir}/%{name}/qx3_camera.py
%{_libexecdir}/%{name}/qx3-icon.png
%{_bindir}/qx3-camera
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/256x256/apps/%{name}.png
/lib/udev/rules.d/72-qx3-microscope.rules
