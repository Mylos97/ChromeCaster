import unittest

from chromecaster.discovery import Device, parse_avahi_line, parse_txt_field, select_device, unescape_avahi

SAMPLE_V4 = (
    '=;wlp2s0;IPv4;Chromecast-ea9b5dd40516d28faadcd0869385ca03;_googlecast._tcp;local;'
    'ea9b5dd4-0516-d28f-aadc-d0869385ca03.local;192.168.158.207;8009;'
    '"rs=" "ct=279848" "nf=1" "bs=FA8FCA6CA5AE" "st=0" "ca=464901" "fn=Living Room TV" '
    '"ic=/setup/icon.png" "md=Chromecast" "ve=05" "rm=D81BDC4EDD2D254D" '
    '"cd=C592FD15A83F4ED88F1BB438D852FD77" "id=ea9b5dd40516d28faadcd0869385ca03"'
)
SAMPLE_V6 = SAMPLE_V4.replace(";IPv4;", ";IPv6;").replace("192.168.158.207", "fe80::5483:5ed9:c37:355a")


def make_device(name: str, host: str, model: str = "Chromecast", id: str | None = None) -> Device:
    return Device(id=id or f"id-{name}", name=name, model=model, host=host)


class AvahiParsingTests(unittest.TestCase):
    def test_parse_ipv4_resolve_line(self) -> None:
        device = parse_avahi_line(SAMPLE_V4)
        self.assertIsNotNone(device)
        assert device is not None
        self.assertEqual(device.name, "Living Room TV")
        self.assertEqual(device.model, "Chromecast")
        self.assertEqual(device.host, "192.168.158.207")
        self.assertEqual(device.port, 8009)
        self.assertEqual(device.id, "ea9b5dd40516d28faadcd0869385ca03")
        self.assertEqual(device.txt["fn"], "Living Room TV")

    def test_ignores_non_ipv4_and_non_resolve_lines(self) -> None:
        self.assertIsNone(parse_avahi_line(SAMPLE_V6))
        self.assertIsNone(parse_avahi_line(SAMPLE_V4.replace("=", "+", 1)))
        self.assertIsNone(parse_avahi_line(""))
        self.assertIsNone(parse_avahi_line("=;wlp2s0;IPv4;x;_airplay._tcp;local;h;1.2.3.4;7000;\"fn=x\""))

    def test_falls_back_to_service_name_when_txt_lacks_fn(self) -> None:
        line = '=;eth0;IPv4;My\\032Cast;_googlecast._tcp;local;h.local;10.0.0.5;8009;"id=abc"'
        device = parse_avahi_line(line)
        assert device is not None
        self.assertEqual(device.name, "My Cast")
        self.assertEqual(device.model, "")
        self.assertEqual(device.id, "abc")

    def test_txt_field_parsing(self) -> None:
        txt = parse_txt_field('"rs=" "fn=Living Room TV" "id=abc=123"')
        self.assertEqual(txt, {"rs": "", "fn": "Living Room TV", "id": "abc=123"})
        self.assertEqual(parse_txt_field(""), {})

    def test_unescape_avahi(self) -> None:
        self.assertEqual(unescape_avahi("Living\\032Room\\032TV"), "Living Room TV")
        self.assertEqual(unescape_avahi("plain"), "plain")
        self.assertEqual(unescape_avahi("a\\\\b"), "a\\b")


class SelectDeviceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.devices = [
            make_device("Living Room TV", "192.168.1.10"),
            make_device("Bedroom Chromecast", "192.168.1.11", model="Chromecast with Google TV"),
        ]

    def test_requires_query_when_multiple_devices(self) -> None:
        with self.assertRaises(LookupError):
            select_device(self.devices)

    def test_single_device_is_selected_automatically(self) -> None:
        only = self.devices[0]
        self.assertEqual(select_device([only]), only)

    def test_substring_query(self) -> None:
        self.assertEqual(select_device(self.devices, "bedroom").name, "Bedroom Chromecast")
        self.assertEqual(select_device(self.devices, "192.168.1.10").name, "Living Room TV")

    def test_exact_name_wins_over_substring(self) -> None:
        devices = [make_device("TV", "10.0.0.1"), make_device("TV (kitchen)", "10.0.0.2")]
        self.assertEqual(select_device(devices, "TV").host, "10.0.0.1")

    def test_ambiguous_query_raises(self) -> None:
        with self.assertRaises(LookupError):
            select_device(self.devices, "Chromecast")  # matches both by model/name

    def test_unknown_query_raises(self) -> None:
        with self.assertRaises(LookupError):
            select_device(self.devices, "garage")

    def test_empty_device_list_raises(self) -> None:
        with self.assertRaises(LookupError):
            select_device([])


if __name__ == "__main__":
    unittest.main()
