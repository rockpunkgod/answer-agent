"""Experimental MouseMux V3 read-only connection check. Does not drive apps."""
import argparse
import json
from helpdesk.mousemux_probe import DEFAULT_URL,MouseMuxProbe


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('status',))
    parser.add_argument('--url',default=DEFAULT_URL,help='Actual Input Mapper Streamable HTTP URL on 127.0.0.1:41760')
    args=parser.parse_args(argv)
    try:result=MouseMuxProbe(args.url).inspect()
    except ValueError as error:parser.error(str(error))
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['status']=='MCP_DISCOVERED_READ_ONLY' else 2


if __name__=='__main__':raise SystemExit(main())
