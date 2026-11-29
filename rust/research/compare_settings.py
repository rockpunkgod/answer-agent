"""Compare all editable settings, persisted JSON and historical coercions on private copies."""
import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from record_contract import config, digest, ROOT
from compare_history import difference


def public(obj, home):
    if Path(obj.pop("data_dir")) != home:
        raise ValueError("unexpected data directory")
    return obj


def exercise(label, seed, actions, executable):
    results = []
    with TemporaryDirectory() as temp:
        reference_home, native_home = (Path(temp, name) for name in ("py", "rs"))
        for home in [reference_home, native_home]:
            home.mkdir()
            if seed is not None:
                (home / "config.json").write_bytes(seed)
        settings = config.load(reference_home)
        with subprocess.Popen([str(executable), str(native_home)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8", cwd=ROOT) as candidate:
            for i, action in enumerate(actions):
                if "changes" in action:
                    try:
                        config.save(settings, action["changes"])
                        expected = {"settings": public(settings.public(), reference_home)}
                    except (ValueError, TypeError) as exc:
                        expected = {"error": str(exc)}
                else:
                    settings = config.load(reference_home)
                    expected = {"settings": public(settings.public(), reference_home)}
                candidate.stdin.write(json.dumps(action,ensure_ascii=False)+"\n")
                candidate.stdin.flush()
                actual = json.loads(candidate.stdout.readline())
                if "settings" in actual:
                    public(actual["settings"],native_home)
                if changed := difference(expected,actual):
                    raise ValueError(f"{label}/{i} {list(action.get('changes',{}))}: {changed}")
                sides = []
                for home in (reference_home,native_home):
                    p=home/"config.json"
                    if not p.is_file():
                        sides.append(None)
                    else:
                        try:
                            sides.append(json.loads(p.read_bytes()))
                        except ValueError:
                            sides.append(digest(p.read_bytes().hex()))
                if changed := difference(*sides):
                    raise ValueError(f"persisted {label}/{i}: {changed}")
                results.append(digest([expected,sides[0]]))
            candidate.stdin.close()
            if candidate.wait(timeout=10):
                raise RuntimeError("native settings reader failed")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable",type=Path)
    parser.add_argument("--settings",type=Path,required=True)
    opts=parser.parse_args()
    actual=opts.settings.read_bytes()
    readonly=config.load(opts.settings.parent)
    enacted=[{}, *({"changes":{name:getattr(readonly, name)}} for name in config.EDITABLE), {}]
    edges=[
        {"max_message_chars":0}, {"model_proxy_port":65536}, {"groups":"测试，甲\n乙"},
        {"answer_delay_seconds":"-0.5"}, {"weekend_duty_start":"5:7"}, {"weekend_duty_start":"27:01"},
        {"mail_notice_to":" a@b.cc； c@d.io "}, {"mail_address":"bad"}, {"mail_smtp_host":"smtp://smtp.qq.com/"},
        {"writing_image_side":100000}, {"u2_reasoning_effort":" Medium "},{"read_cursor_mode":"old"},
        {"remote_enabled":"true"}, {"local_model_url":"http://[::1]:11434/"},
        {"poll_seconds":5,"local_model_url":"https://example.org"}, {"initially_enabled":{"skip":True},"unrelated":True}
    ]
    suites=[
        ("deployed",actual,enacted),
        ("old",json.dumps({"max_message_chars":"0","resync_after_hours":"3.5","paper_bank_mode":"on",
                          "self_display_name":None,"print_reader":"missing","unknown":1}).encode(),[{},*({"changes":x} for x in edges),{}]),
        ("empty",None,[{},{"changes":{}},{}]),
        ("corrupt",b"{bad",[{},{"changes":{"max_message_chars":"100"}},{}])
    ]
    first=None
    for i in range(3):
        signatures=[value for name,seed,actions in suites for value in exercise(name,seed,actions,opts.executable.resolve())]
        if first is None:
            first=signatures
        elif signatures!=first:
            raise RuntimeError("reference or candidate changed across runs")
        print(f"round {i+1}: {len(config.EDITABLE)} editable settings, {len(signatures)} matching results and disk states; {digest(signatures)}")


if __name__=="__main__":
    main()
