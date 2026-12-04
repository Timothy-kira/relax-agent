"""Process-local compatibility for Kaggle 2.2.4 model instance reads.

The upstream instance list describes a model ref as an instance ref and omits
instance identity from its display fields. Its unversioned files call also
omits the version required by the files endpoint. Keep these repairs in the
plugin: all other commands, including explicit ``instances versions files``,
continue through the upstream CLI unchanged.
"""

from __future__ import annotations

import argparse
import sys


def _command_offset(argv: list[str]) -> int:
    offset = 0
    while offset < len(argv) and argv[offset] in ("-W", "--no-warn"):
        offset += 1
    return offset


def handles(argv: list[str]) -> bool:
    """Recognize only the affected reads, without importing/authenticating Kaggle."""
    args = argv[_command_offset(argv):]
    return (
        len(args) >= 3
        and args[0] in ("models", "m")
        and args[1] in ("instances", "i", "variations", "v")
        and args[2] in ("list", "files")
    )


def model_instance_files(api, model_instance, page_token=None, page_size=20,
                         csv_display=False):
    """Resolve the current version, then use the working versioned SDK call.

    Preserve FileList and its field names for existing instance-files callers.
    A pinned read uses the existing upstream command instead:
    ``models instances versions files owner/model/framework/instance/N``.
    """
    from kaggle.api.kaggle_api_extended import FileList

    api.split_model_instance_string(model_instance)
    instance = api.model_instance_get(model_instance)
    version = getattr(instance, "version_number", None)
    if type(version) is not int or version <= 0:
        raise ValueError("The model instance has no current positive version number")
    response = api.model_instance_version_files(
        f"{model_instance}/{version}", page_token=page_token, page_size=page_size,
        csv_display=csv_display,
    )
    if response is None:
        return FileList({"files": [], "nextPageToken": ""})
    return FileList.from_response(response)


def model_instances_list_cli(api, model, page_token=None, page_size=20,
                             csv_display=False, output_format=None):
    response = api.model_instances_list(model, page_size=page_size, page_token=page_token)
    if response.next_page_token:
        print(f"Next Page Token = {response.next_page_token}")
    if not response.instances:
        print("No instances found")
        return

    # Retain existing output keys and projection aliases, then expose actual
    # instance identity. Never dump the full response (it has signed URLs).
    fields = list(api.model_instance_fields)
    labels = list(api.model_instance_labels)
    for field in ("ownerSlug", "modelSlug", "slug", "framework"):
        if field not in fields:
            fields.append(field)
            labels.append(field)
    api.print_results(response.instances, fields, labels,
                      csv_display=csv_display, output_format=output_format)


def main(argv: list[str], api=None) -> int:
    if not handles(argv):
        raise ValueError("Compatibility entry point only supports models instances list/files")
    offset = _command_offset(argv)
    command = argv[offset + 2]
    parser = argparse.ArgumentParser(prog=f"kaggle models instances {command}")
    if command == "list":
        parser.add_argument("model", help="Model URL suffix in format <owner>/<model-name>")
    else:
        parser.add_argument(
            "model_instance",
            help="Model instance URL suffix in format <owner>/<model-name>/<framework>/<instance-slug>",
        )
        parser.epilog = (
            "Lists the current version. For an explicit version use: kaggle models instances "
            "versions files <owner>/<model-name>/<framework>/<instance-slug>/<version-number>"
        )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("-v", "--csv", dest="csv_display", action="store_true",
                        help="Print results as CSV")
    output.add_argument("--format", dest="output_format",
                        help="Print results as csv, table or json; optional projection: json(field1,field2)")
    parser.add_argument("--page-size", default=20, type=int,
                        help="Number of items per page (default: 20, max: 200)")
    parser.add_argument("--page-token", help="Page token for results paging")
    args = parser.parse_args(argv[offset + 3:])

    # --help must remain local and require no Kaggle import or API access.
    if api is None:
        from kaggle import api
        if not api._authenticated:
            api.authenticate()
    if offset:
        type(api).already_printed_version_warning = True

    from requests.exceptions import HTTPError
    try:
        options = dict(page_token=args.page_token, page_size=args.page_size,
                       csv_display=args.csv_display)
        if command == "list":
            model_instances_list_cli(api, args.model, output_format=args.output_format, **options)
        else:
            result = model_instance_files(api, args.model_instance, **options)
            if result and result.files is not None:
                api.print_results(result.files, api.dataset_file_fields,
                                  csv_display=args.csv_display, output_format=args.output_format)
    except HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            from kaggle.api.kaggle_api_extended import print_auth_help
            print_auth_help()
        else:
            print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("User cancelled operation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
