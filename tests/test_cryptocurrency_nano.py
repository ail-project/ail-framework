import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

BIN = Path(__file__).resolve().parents[1] / 'bin'
sys.path.append(str(BIN))


def _stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    return module


class _SubtypeObject:
    def __init__(self, obj_type, id, subtype=None):
        self.type = obj_type
        self.id = id
        self.subtype = subtype


class _ConfigLoader:
    def get_config_str(self, section, key):
        return ''


def _load_cryptocurrencies():
    # Only the address checks are under test: stand in for the web, MISP, config and
    # database layers so the module can be imported without a running AIL instance.
    stubs = {
        'flask': _stub('flask', url_for=lambda *args, **kwargs: ''),
        'pymisp': _stub('pymisp', MISPObject=object),
        'lib.ConfigLoader': _stub('lib.ConfigLoader', ConfigLoader=_ConfigLoader),
        'lib.ail_misp': _stub('lib.ail_misp', finalize_misp_object=lambda *args, **kwargs: None),
        'lib.objects.abstract_subtype_object': _stub(
            'lib.objects.abstract_subtype_object',
            AbstractSubtypeObject=_SubtypeObject,
            AbstractSubtypeObjects=object,
            get_all_id=lambda *args, **kwargs: [],
        ),
    }
    spec = importlib.util.spec_from_file_location('ail_cryptocurrencies_under_test', BIN / 'lib' / 'objects' / 'CryptoCurrencies.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs), patch.dict(os.environ, {'AIL_BIN': str(BIN)}):
        spec.loader.exec_module(module)
    return module


CryptoCurrencies = _load_cryptocurrencies()

# The burn address (public key of all zeros) and the genesis account, both on the live network.
BURN = 'nano_1111111111111111111111111111111111111111111111111111hifc8npp'
GENESIS = 'nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3'


@pytest.mark.parametrize('address', (BURN, GENESIS, 'xrb_' + BURN[len('nano_'):]))
def test_nano_address_with_valid_checksum_is_accepted(address):
    crypto = CryptoCurrencies.CryptoCurrency(address, 'nano')
    assert crypto.is_valid_address()
    assert crypto.get_currency_symbol() == 'XNO'


@pytest.mark.parametrize('address', (
    BURN[:-1] + 'q',             # last checksum character changed
    GENESIS[:-8] + 'hifc8npp',   # genesis key with the burn address checksum
    'nano_4' + BURN[6:],         # first character must be 1 or 3 (top 4 bits are zero)
    BURN[:-1],                   # one character short
    BURN[:-1] + '0',             # 0 is not in the Nano alphabet
))
def test_nano_address_shape_or_checksum_mismatch_is_rejected(address):
    assert not CryptoCurrencies.CryptoCurrency(address, 'nano').is_valid_address()
