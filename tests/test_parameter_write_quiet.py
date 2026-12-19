"""Offline parameter pacing checks; no serial handle or hardware access."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'app'))
import protocol


class ParameterWriteQuietTests(unittest.TestCase):
    def test_every_sp_and_hy_write_waits_only_for_missing_quiet_time(self):
        for register in protocol.SP_REGISTERS+protocol.HY_REGISTERS:
            with self.subTest(register=register):
                controller=protocol.SerialController('OFFLINE')
                controller._last_exchange=10.
                value=450 if register in protocol.SP_REGISTERS else 1
                with patch.object(protocol.time,'monotonic',return_value=10.05), \
                        patch.object(protocol.time,'sleep') as sleep, \
                        patch.object(controller,'_exchange') as exchange:
                    controller._write(register,value)
                sleep.assert_called_once()
                self.assertAlmostEqual(sleep.call_args.args[0],.15)
                exchange.assert_called_once_with(protocol.build_write(1,register,value))
                self.assertEqual(controller.timeout,.4)

    def test_already_elapsed_quiet_time_adds_no_sleep(self):
        for register in (protocol.SP_REGISTERS[0],protocol.HY_REGISTERS[0]):
            controller=protocol.SerialController('OFFLINE');controller._last_exchange=10.
            with patch.object(protocol.time,'monotonic',return_value=10.25), \
                    patch.object(protocol.time,'sleep') as sleep, \
                    patch.object(controller,'_exchange') as exchange:
                controller._write(register,1)
            sleep.assert_not_called();exchange.assert_called_once()

    def test_output_disable_and_enable_commands_have_no_parameter_delay(self):
        for register in protocol.OUTPUT_REGISTERS:
            for value in (0,1):
                with self.subTest(register=register,value=value):
                    controller=protocol.SerialController('OFFLINE');controller._last_exchange=10.
                    with patch.object(protocol.time,'monotonic',return_value=10.001), \
                            patch.object(protocol.time,'sleep') as sleep, \
                            patch.object(controller,'_exchange') as exchange:
                        controller._write(register,value)
                    sleep.assert_not_called()
                    exchange.assert_called_once_with(protocol.build_write(1,register,value))

    def test_parameter_failure_is_not_replayed_and_timeout_is_unchanged(self):
        for error in (protocol.SerialResponseTimeout('offline timeout'),protocol.SerialTransactionError('offline CRC')):
            controller=protocol.SerialController('OFFLINE');controller._last_exchange=10.
            with patch.object(protocol.time,'monotonic',return_value=10.05), \
                    patch.object(protocol.time,'sleep') as sleep, \
                    patch.object(controller,'_exchange',side_effect=error) as exchange:
                with self.assertRaises(type(error)) as caught:controller._write(protocol.HY_REGISTERS[0],1)
            self.assertIs(caught.exception,error)
            sleep.assert_called_once();exchange.assert_called_once()
            self.assertEqual(controller.timeout,.4)

    def test_invalid_parameter_request_never_waits_or_sends(self):
        controller=protocol.SerialController('OFFLINE')
        with patch.object(protocol.time,'sleep') as sleep,patch.object(controller,'_exchange') as exchange:
            with self.assertRaises(ValueError):controller._write(protocol.HY_REGISTERS[0],0)
        sleep.assert_not_called();exchange.assert_not_called()


if __name__=='__main__':unittest.main(verbosity=2)
