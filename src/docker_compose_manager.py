"""
Docker Compose Manager
Manages containers that are part of Docker Compose projects
"""
import docker
from typing import Dict, List, Optional

from container_listing import list_containers

# Standard Docker Compose labels
COMPOSE_PROJECT_LABEL = 'com.docker.compose.project'
COMPOSE_SERVICE_LABEL = 'com.docker.compose.service'
COMPOSE_WORKING_DIR_LABEL = 'com.docker.compose.project.working_dir'
COMPOSE_CONFIG_FILES_LABEL = 'com.docker.compose.project.config_files'
COMPOSE_DEPENDS_ON_LABEL = 'com.docker.compose.depends_on'
COMPOSE_ONE_OFF_LABEL = 'com.docker.compose.oneoff'


class ComposeProjectInfo:
    """Information about a Docker Compose project"""

    def __init__(self, project_name: str, containers: List):
        self.project_name = project_name
        self.containers = containers

    def get_container_count(self) -> int:
        """Number of containers in the project"""
        return len(self.containers)

    def get_working_dir(self) -> Optional[str]:
        """Returns the project's working directory"""
        if self.containers:
            return self.containers[0].labels.get(COMPOSE_WORKING_DIR_LABEL)
        return None

    def get_config_files(self) -> Optional[str]:
        """Returns the path to the docker-compose.yml"""
        if self.containers:
            return self.containers[0].labels.get(COMPOSE_CONFIG_FILES_LABEL)
        return None


class ComposeDetector:
    """Detects whether a container is part of a Compose project"""

    @staticmethod
    def is_compose_container(container) -> bool:
        """
        Checks whether a container is part of a Compose project.

        Args:
            container: Docker SDK container object

        Returns:
            bool: True if it is part of a Compose project
        """
        return COMPOSE_PROJECT_LABEL in container.labels

    @staticmethod
    def get_project_name(container) -> Optional[str]:
        """
        Returns the Compose project name of a container.

        Args:
            container: Docker SDK container object

        Returns:
            str: Project name or None if not a Compose container
        """
        return container.labels.get(COMPOSE_PROJECT_LABEL)

    @staticmethod
    def get_service_name(container) -> Optional[str]:
        """
        Returns the service name within the Compose project.

        Args:
            container: Docker SDK container object

        Returns:
            str: Service name or None if not a Compose container
        """
        return container.labels.get(COMPOSE_SERVICE_LABEL)

    @staticmethod
    def is_one_off(container) -> bool:
        """
        Whether a container is what a `docker compose run` made: it carries the
        labels of the service it was run from, but is none of its containers.
        """
        return str((container.labels or {}).get(COMPOSE_ONE_OFF_LABEL)).lower() == 'true'

    @staticmethod
    def get_compose_info(container) -> Optional[Dict[str, str]]:
        """
        Extracts all Compose information from a container.

        Args:
            container: Docker SDK container object

        Returns:
            dict: Compose information or None if not part of a Compose project
        """
        if not ComposeDetector.is_compose_container(container):
            return None
        
        return {
            'project': container.labels.get(COMPOSE_PROJECT_LABEL),
            'service': container.labels.get(COMPOSE_SERVICE_LABEL),
            'working_dir': container.labels.get(COMPOSE_WORKING_DIR_LABEL),
            'config_files': container.labels.get(COMPOSE_CONFIG_FILES_LABEL),
            'depends_on': container.labels.get(COMPOSE_DEPENDS_ON_LABEL, ''),
        }


class ComposeProjectManager:
    """Manages operations on entire Docker Compose projects"""

    def __init__(self, client=None, where=""):
        self.client = client or docker.from_env()
        # The host, for the listing's log line.
        self.where = where

    def get_all_projects(self) -> Dict[str, ComposeProjectInfo]:
        """
        Returns all detected Compose projects.

        Returns:
            dict: Dictionary {project_name: ComposeProjectInfo}
        """
        # From the list in one request: a project is its labels and names,
        # which the list carries. See container_listing.
        all_containers = list_containers(self.client, all=True, where=self.where)
        projects = {}

        for container in all_containers:
            project_name = ComposeDetector.get_project_name(container)
            if project_name:
                if project_name not in projects:
                    projects[project_name] = []
                projects[project_name].append(container)

        # Convert to ComposeProjectInfo
        result = {}
        for project_name, containers in projects.items():
            result[project_name] = ComposeProjectInfo(project_name, containers)

        return result

    def get_project_containers(self, project_name: str) -> List:
        """
        Returns all containers belonging to a Compose project.

        Args:
            project_name: Compose project name

        Returns:
            list: List of containers in the project
        """
        filters = {
            'label': f'{COMPOSE_PROJECT_LABEL}={project_name}'
        }
        return list_containers(self.client, all=True, filters=filters, where=self.where)

    def get_project_info(self, project_name: str) -> Optional[ComposeProjectInfo]:
        """
        Returns full information about a Compose project.

        Args:
            project_name: Project name

        Returns:
            ComposeProjectInfo: Project information or None if it doesn't exist
        """
        containers = self.get_project_containers(project_name)
        if not containers:
            return None
        return ComposeProjectInfo(project_name, containers)

    def get_service_dependencies(self, container) -> List[str]:
        """
        Returns the dependencies (depends_on) of a service.

        Args:
            container: Container to get dependencies from

        Returns:
            list: List of service names this service depends on
        """
        depends_on = container.labels.get(COMPOSE_DEPENDS_ON_LABEL, '')
        if not depends_on:
            return []

        # The format can be:
        # - "service1,service2"
        # - "service1:service_started:false,service2:service_started:false"
        # We need to extract only the service name
        dependencies = []
        for dep in depends_on.split(','):
            dep = dep.strip()
            if dep:
                # Extract only the service name (before the first ':')
                service_name = dep.split(':')[0].strip()
                if service_name:
                    dependencies.append(service_name)

        return dependencies

    def get_dependency_condition(self, container, parent_service_name: str) -> Optional[str]:
        """
        Returns the depends_on condition that `container` declared for
        `parent_service_name`, as set by Docker Compose in the
        `com.docker.compose.depends_on` label.

        Possible values: 'service_started', 'service_healthy',
        'service_completed_successfully', or None when the label has no
        entry for that parent (or uses the short list form, which has no
        explicit condition and is equivalent to 'service_started').
        """
        depends_on = container.labels.get(COMPOSE_DEPENDS_ON_LABEL, '')
        if not depends_on:
            return None

        for dep in depends_on.split(','):
            dep = dep.strip()
            if not dep:
                continue
            parts = dep.split(':')
            if parts[0].strip() != parent_service_name:
                continue
            # Long form: "service:condition[:restart]"
            if len(parts) >= 2 and parts[1].strip():
                return parts[1].strip()
            # Short form: bare service name, no explicit condition
            return 'service_started'

        return None

    def sort_containers_by_dependencies(self, containers: List) -> List:
        """
        Sorts containers by their dependencies (topological sort).
        Containers without dependencies come first.

        Args:
            containers: List of containers to sort

        Returns:
            list: Containers sorted according to dependencies
        """
        # A service can have several: its replicas, or what a `compose run`
        # left behind. One each was kept, and stopping a project stopped one
        # replica of three.
        by_service = {}
        for container in containers:
            by_service.setdefault(ComposeDetector.get_service_name(container), []).append(container)
        # Containers with the project's label and no service: they are part of
        # no dependency, and go at the end.
        orphans = by_service.pop(None, [])

        # The services each one depends on, of the ones that are here
        dependencies = {service: {dep for container in of_service for dep in self.get_service_dependencies(container)
                                  if dep in by_service}
                        for service, of_service in by_service.items()}

        # Topological sort (Kahn's algorithm), alphabetical when it is all the same
        in_degree = {service: len(deps) for service, deps in dependencies.items()}
        queue = [service for service, degree in in_degree.items() if degree == 0]
        sorted_services = []
        while queue:
            queue.sort()
            service = queue.pop(0)
            sorted_services.append(service)
            for other_service, deps in dependencies.items():
                if service in deps and other_service not in sorted_services:
                    in_degree[other_service] -= 1
                    if in_degree[other_service] == 0:
                        queue.append(other_service)

        # The ones in a cycle go after the rest
        sorted_services.extend(sorted(set(by_service) - set(sorted_services)))

        return [container for service in sorted_services
                for container in sorted(by_service[service], key=lambda c: c.name)] + orphans

    def get_transitive_dependents(self, containers: List, target_service_name: str) -> List:
        """
        Returns all containers in the project that depend (directly or transitively)
        on the target service, sorted topologically (dependencies first).

        The target service itself is NOT included in the result.

        Args:
            containers: List of containers in the Compose project
            target_service_name: Service whose dependents we want to find

        Returns:
            list: Containers that depend on target_service_name, sorted by dependency order
        """
        containers = [container for container in containers if not ComposeDetector.is_one_off(container)]
        # Reverse dependencies: who depends on whom
        reverse_deps = {}
        for container in containers:
            for dep in self.get_service_dependencies(container):
                reverse_deps.setdefault(dep, set()).add(ComposeDetector.get_service_name(container))

        # BFS from the target to collect all transitive dependents
        dependents = set()
        queue = list(reverse_deps.get(target_service_name, ()))
        while queue:
            service = queue.pop(0)
            if service in dependents or service in (target_service_name, None):
                continue
            dependents.add(service)
            queue.extend(reverse_deps.get(service, ()))

        return self.sort_containers_by_dependencies(
            [container for container in containers if ComposeDetector.get_service_name(container) in dependents])
