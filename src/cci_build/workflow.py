"""
    Main workflow for building the packages.
"""
from os import path
from pathlib import Path
from typing import Tuple, List, Optional, Any

from conan.api.conan_api import ConanAPI
from conan.api.model import RecipeReference, Remote, ListPattern, PackagesList
from conan.api.output import ConanOutput
from conan.cli.formatters.graph.graph import _render_graph
from conan.errors import ConanException
from conan.cli.formatters.graph.info_graph_html import graph_info_html
from conan.internal.errors import NotFoundException
from conan.internal.graph.graph import DepsGraph, BINARY_BUILD
from conan.internal.graph.install_graph import InstallGraph
from conan.internal.model.profile import Profile

from cci_build.conan_centre_index import find_cci_conanfile
from cci_build.conan_client import ConanClient
from cci_build.error.exception import PackageFileError
from cci_build.model.context import Context
from cci_build.model.settings.types import PackageEntry
from cci_build.package_parser import load_package_string
from cci_build.profile_matcher import include_rules
from cci_build.teamcity import teamcity_build_statistic, publish_teamcity_artifact, teamcity_build_problem
from cci_build.template.render import render_packages_file


class Workflow:
    """
        Run a conan workflow to build all missing packages in a jFrog Artifactory repository.

        see:
           - https://docs.conan.io/2/reference/commands/graph/info.html
           - https://docs.conan.io/2/reference/extensions/python_api/GraphAPI.html
    """

    def __init__(self, api: ConanAPI, logger: ConanOutput):
        self.profile_build: Optional[Profile] = None
        self.profile_host: Optional[Profile] = None
        self.conan = ConanClient(api)
        self.api = api
        self.log = logger

    def run(self, ctx: Context) -> int:
        """
            Perform a minimal build of one host (target) profile. The inputs
            to the process are:
               - the local package list configuration file
               - a local filesystem copy of a CCI

            The state is help in:
               - a jFrog Artifactory repository

            The pre-requisites are:
               - this script
               - conan installed and configured with profiles
               - a conan remote configured and authenticated to the Artifactory repository

        """

        for config_path in ctx.conan_config or []:
            self.log.info(f"Install configuration path '{config_path}'")
            self.api.config.install(config_path, verify_ssl=True)

        self.profile_host = self.api.profiles.get_profile([ctx.host_profile])
        if self.profile_host is None:
            raise ModuleNotFoundError(f"No profile found for '{ctx.host_profile}'")

        self.profile_build = self.api.profiles.get_profile(
            [ctx.build_profile]) if ctx.build_profile else self.api.profiles.get_default_build()
        if self.profile_build is None:
            raise ModuleNotFoundError(f"No profile found for '{ctx.build_profile}'")

        # Load the configuration file which describes packages in the local CCI that need to be built
        t = render_packages_file(Path(ctx.packages_filename), self.profile_build, self.profile_host)
        pkgs = load_package_string(t)
        self.log.info(f"Found {len(pkgs)} packages")
        teamcity_build_statistic(self.log, "CONAN_PACKAGE_COUNT", len(pkgs))
        for pkg in pkgs:
            self.log.info(f"Processing package '{pkg.name}:{pkg.version if pkg.version else "*"}'")

        if ctx.remote:
            remote = self.api.remotes.get(ctx.remote)
            remotes = [remote] if remote else []

            #
            # Using the local CCI, map the desired packages to the exact recipe and version to be built
            # and filter which packages should be included based on the profile filter criteria.
            #
            refs = self.filter_package_names(ctx, pkgs)

            self.sync_recipies(refs, remote)
            self.reconcile_local_recipies(refs, remote)
            graph = self.build_package_graph(refs, remotes, force_build=ctx.force_build)

            if ctx.html_graph:
                html_path = self.dependency_graph_html(graph)
                publish_teamcity_artifact(self.log, "conan-graph.zip", html_path)

            if not self.install_and_upload_missing(graph, remote, remotes):
                return 99  # failure

            return 0
        else:
            raise NotFoundException("No remote configured")

    def filter_package_names(self, ctx: Context, pkgs: list[PackageEntry]) -> List[Tuple[RecipeReference, Path]]:
        """
            Given the list of packages to build, filter them based on the host profile.
        """
        refs = []
        for pkg in pkgs:

            # Check if the profile rules in the configuration file allow this 'host' profile
            if include_rules(pkg.profiles, ctx.host_profile):

                # Given the package/profile/version needs to be present, resolve the package
                # and the version in the CCI.
                version, conanfile = find_cci_conanfile(ctx.cci_root, pkg.name, pkg.version)
                if version:
                    ref = RecipeReference(name=pkg.name, version=version, user=ctx.user, channel=ctx.channel)
                    refs.append((ref, conanfile,))
                    self.log.info(f"Found CCI reference '{ref.name}:{ref.version}'")
                else:
                    self.log.error("Can not determine version for package '%s'", pkg.name)
                    raise PackageFileError()
            else:
                self.log.info("Skipping package '%s' as it does not match the host profile", pkg.name)
        return refs

    def sync_recipies(self, refs: List[Tuple[RecipeReference, Path]], remote: Remote) -> None:
        """
            Export all recipies unconditionally into the local conan cache
            from the CCI recipes.
        """
        active_remotes = self.conan.api.remotes.list()
        to_upload = PackagesList()
        for ref, conanfile_path in refs:
            clean_conanfile_path = str(Path(conanfile_path).resolve().absolute())

            # 1. Always export from the CCI -> local cache (computes the fresh rrev)
            self.log.info(f'Exporting recipe "{ref}" from CCI')
            exported_ref, _ = self.conan.api.export.export(
                path=clean_conanfile_path,
                name=ref.name, version=str(ref.version),
                user=ref.user, channel=ref.channel,
                remotes=[])

            # 2. Re-select the exact exported revision from the cache
            pattern = ListPattern(exported_ref.repr_notime())  # name/version@user/channel#rrev
            pkg_list = self.conan.api.list.select(pattern, remote=None)
            self.log.info(f'Will upload recipes "{exported_ref.repr_notime()}" to "{remote.name}"')
            to_upload.merge(pkg_list)

        # 3. Upload all recipes revision to the remote BEFORE any resolution.
        #    upload_full skips it if the rrev is already upstream.
        if to_upload:
            self.log.info(f'Uploading recipes to "{remote.name}"')
            self.conan.api.upload.upload_full(package_list=to_upload, remote=remote, enabled_remotes=[remote])

    def reconcile_local_recipies(self, refs: List[Tuple[RecipeReference, Path]], remote: Remote) -> None:
        """
            Reconcile the local cache with the remote. The local cache should only
            contain recipe revisions that exist on the remote with the *same*
            timestamp. Any local revision not present at the remote (including a
            locally-exported copy whose timestamp diverges from the server's) is
            deleted, so graph resolution re-fetches the authoritative server copy
            and the "Reference already exists" timestamp conflict cannot occur.
        """

        for ref, _ in refs:
            # Full identity (rrev + timestamp) of every revision on the remote.
            try:
                remote_revs = self.conan.api.list.recipe_revisions(ref, remote=remote)
            except NotFoundException:
                remote_revs = []
            remote_ids = {f"{r.repr_notime()}%{r.timestamp}" for r in remote_revs}

            # Every revision currently in the local cache for this reference.
            try:
                local_revs = self.conan.api.list.recipe_revisions(ref, remote=None)
            except NotFoundException:
                local_revs = []

            for local_rev in local_revs:
                local_id = f"{local_rev.repr_notime()}%{local_rev.timestamp}"
                if local_id not in remote_ids:
                    self.log.info(
                        f'Removing local recipe "{local_id}" not present at remote "{remote.name}"')
                    self.conan.api.remove.recipe(local_rev)


    def build_package_graph(
            self, packages: List[Tuple[RecipeReference, Path]], remotes: List[Remote], force_build: bool) -> DepsGraph:
        """
            For each of the packages, add it to the package graph.
        """
        self.log.info(f"Load graph required for {len(packages)} packages")
        requires = [ref for ref, _ in packages]
        deps_graph = self.api.graph.load_graph_requires(
            requires,
            tool_requires=None,
            profile_host=self.profile_host, profile_build=self.profile_build,
            lockfile=None,
            remotes=remotes,
            update=True)
        # Stop now if there was an error
        deps_graph.report_graph_error()

        # Mark only remote-missing binaries for build (replaces make_build_graph/make_one).
        # If running a force build, then mark only the packages from the conanfile for build
        # (this will exclude build_tools from cross-compilation).
        build_mode = ["missing"] if not force_build else [f"{ref.name}/{ref.version}" for ref, _ in packages]

        self.log.info("Analyzing graph dependencies")
        self.api.graph.analyze_binaries(
            deps_graph, build_mode=build_mode, remotes=remotes, update=True)

        return deps_graph

    def dependency_graph_html(self, deps_graph: DepsGraph) -> str:
        """
            Render the dependency graph as HTML, using the same template as
            `conan graph info --format=html`.

            A file named graph.html in the Conan cache templates folder replaces
            the built-in page. That is how to point vis-network at a local script
            instead of the Cloudflare copy.

            see:
              - https://docs.conan.io/2/reference/commands/graph/info.html
        """
        template_folder = path.join(self.api.cache_folder, "templates")
        user_template = path.join(template_folder, "graph.html")
        template = graph_info_html
        if path.isfile(user_template):
            with open(user_template, "r", encoding="utf-8", newline="") as handle:
                template = handle.read()

        html_path = path.abspath("conan-graph.html")
        with open(html_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(_render_graph(deps_graph, template, template_folder))
        return html_path

    def install_and_upload_missing(self, graph: DepsGraph, remote: Remote, remotes: list[Remote] | list[Any]) -> bool:
        """
            Locally build those binaries (for the given profile) that are missing at the remote.
        """
        # The install order must be computed before installing: Conan updates the graph
        # nodes during the install, so rebuilding it afterwards can fail or regroup packages.
        install_order = InstallGraph(graph).install_order(flat=True)
        self._report_build_order(install_order)

        install_error = self.api.install.install_binaries(deps_graph=graph, remotes=remotes, return_install_error=True)

        built = PackagesList()
        for node in graph.nodes:
            # a completed build has a package revision; a failed one does not
            if node.binary == BINARY_BUILD and node.pref.revision:
                built.add_ref(node.ref)
                built.add_pref(node.pref)

        # How many packages were built this run
        built_count = len(built.serialize())
        teamcity_build_statistic(self.log, "CONAN_BUILT_COUNT", built_count)

        # Total dependencies found
        total_dependencies = len([node for node in graph.nodes if node.ref])
        teamcity_build_statistic(self.log, "CONAN_PACKAGE_DEPENDENCIES", total_dependencies)

        if built:
            self.log.info(f"Upload {built_count} packages")
            self.api.upload.upload_full(
                built, remote, enabled_remotes=remotes, check_integrity=True, dry_run=False)
        else:
            self.log.info("No new packages to upload")

        if install_error is not None:
            self._report_build_problem(install_order, install_error)
            return False

        return True

    def _report_build_problem(self, install_order: list[Any], install_error: ConanException) -> None:
        """
            Report the package that failed to build, and each package that was never built, as TeamCity build problems.
        """
        pending = [package.nodes[0].pref
                   for recipe in install_order
                   for package in recipe.packages.values()
                   if package.binary == BINARY_BUILD and not package.nodes[0].prev]

        # Conan stops at the first failure, so the first pending package is the one that failed, unless
        # the error came from another step (e.g. a download), whose message won't start with its reference.
        error_text = str(install_error)
        if pending and error_text.startswith(f"{pending[0].ref}:"):
            failed, unbuilt = pending[0], pending[1:]
        else:
            failed, unbuilt = None, pending

        self.log.error(error_text)

        reason = error_text.splitlines()[0] if error_text else type(install_error).__name__
        identity = f"conan_build_{failed.ref.name}" if failed else "conan_install_failed"
        teamcity_build_problem(self.log, f"Conan build failed: {reason}", identity)

        stopped_at = f" (Conan stopped after {failed.ref} failed)" if failed else ""
        for pref in {pref.ref.name: pref for pref in unbuilt}.values():
            teamcity_build_problem(
                self.log, f"Not built: {pref.ref}{stopped_at}", f"conan_not_built_{pref.ref.name}")

    def _report_build_order(self, install_order: list[Any]) -> None:
        """
            Log which packages are about to be built
        """
        to_build = [package
                    for recipe in install_order
                    for package in recipe.packages.values()
                    if package.binary == BINARY_BUILD]

        self.log.info(f"Building {len(to_build)} missing packages")
        for index, package in enumerate(to_build, start=1):
            self.log.info(f"  {index} of {len(to_build)}: {package.nodes[0].pref} ({package.context})")
