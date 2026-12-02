# gmab/providers/hetzner.py

import requests
import time
from gmab.providers.base import ProviderBase, ConfigField
from gmab.utils.naming import make_label

class HetznerProvider(ProviderBase):
    """
    Provider implementation for Hetzner Cloud.
    """

    name = "hetzner"

    CONFIG_SCHEMA = [
        ConfigField("api_key", "API Key", secret=True, required=True),
        ConfigField("default_region", "Default region", default="nbg1"),
        ConfigField("default_image", "Default image", default="ubuntu-22.04"),
        # cpx11 is US-only now; cpx22 is the smallest x86 type available in EU
        # locations (nbg1/fsn1/hel1). Type/location availability shifts over time:
        # cross-check GET /v1/server_types against GET /v1/datacenters.
        ConfigField("default_type", "Default instance type", default="cpx22"),
    ]

    def __init__(self, provider_cfg):
        """
        Initialize the Hetzner provider with the given configuration.
        
        Args:
            provider_cfg (dict): Hetzner provider configuration including API token, etc.
        """
        super().__init__(provider_cfg)
        
        # Validate required config values
        api_key = provider_cfg.get('api_key')
        if not api_key:
            raise ValueError("Hetzner requires an API key to be configured")
            
        self.api_url = "https://api.hetzner.cloud/v1"
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

    def _get_instance_expiry_info(self, labels):
        """
        Helper method to get expiry information from instance labels.
        
        Args:
            labels (dict): Key-value labels from the Hetzner instance
            
        Returns:
            tuple: (creation_time, lifetime_minutes, is_expired)
        """
        creation_time = 0
        lifetime_minutes = 60
        
        # In Hetzner, we store these as gmab-creation-time and gmab-lifetime
        creation_time = int(labels.get("gmab-creation-time", "0"))
        lifetime_minutes = int(labels.get("gmab-lifetime", "60"))

        is_expired = self.is_expired(creation_time, lifetime_minutes)
        return creation_time, lifetime_minutes, is_expired

    def _get_or_create_ssh_key(self, ssh_key_content):
        """
        Helper method to get existing SSH key or create a new one.
        
        Args:
            ssh_key_content (str): The SSH public key content
            
        Returns:
            int: SSH key ID
            
        Raises:
            Exception: If SSH key cannot be created or found
        """
        try:
            # First list existing SSH keys
            list_response = requests.get(
                f"{self.api_url}/ssh_keys",
                headers=self.headers,
                timeout=30
            )
            
            if list_response.status_code != 200:
                raise Exception(f"Failed to list SSH keys: {list_response.text}")
                
            # Check if we have a matching key
            ssh_keys = list_response.json()["ssh_keys"]
            for key in ssh_keys:
                if key["public_key"].strip() == ssh_key_content.strip():
                    return key["id"]
            
            # If no matching key found, create new one
            ssh_key_name = make_label(prefix="gmab-key", length=8)
            create_response = requests.post(
                f"{self.api_url}/ssh_keys",
                headers=self.headers,
                json={
                    "name": ssh_key_name,
                    "public_key": ssh_key_content
                },
                timeout=30
            )

            if create_response.status_code != 201:
                raise Exception(f"Failed to create SSH key: {create_response.text}")

            return create_response.json()["ssh_key"]["id"]
            
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error when managing SSH keys: {str(e)}")
        except Exception as e:
            raise Exception(f"Failed to get or create SSH key: {str(e)}")

    def spawn_instance(self, image=None, region=None, ssh_key_path=None, lifetime_minutes=None):
        """
        Create a new Hetzner Cloud server.
        
        Args:
            image (str, optional): The Hetzner image to use
            region (str, optional): The location to create the server in
            ssh_key_path (str, optional): Path to the SSH public key to use
            lifetime_minutes (int, optional): Lifetime of the server in minutes
            
        Returns:
            dict: Server information including ID, IP, etc.
            
        Raises:
            ValueError: If API key is missing
            FileNotFoundError: If SSH key file doesn't exist
            Exception: For API errors or other failures
        """
        # Use provided values or fall back to defaults
        default_type = self.provider_cfg.get("default_type", "cpx22")
        default_image = self.provider_cfg.get("default_image", "ubuntu-22.04")
        default_region = self.provider_cfg.get("default_region", "nbg1")

        chosen_image = image or default_image
        chosen_region = region or default_region
        
        if lifetime_minutes is None:
            lifetime_minutes = 60

        # Current timestamp for creation time
        creation_time = int(time.time())

        # Read SSH key
        ssh_key_content = self._read_ssh_key(ssh_key_path)

        # Generate a unique name
        instance_name = make_label()

        try:
            # Get or create SSH key
            ssh_key_id = self._get_or_create_ssh_key(ssh_key_content)

            # Create the server with Hetzner-compliant labels
            create_response = requests.post(
                f"{self.api_url}/servers",
                headers=self.headers,
                json={
                    "name": instance_name,
                    "server_type": default_type,
                    "image": chosen_image,
                    "location": chosen_region,
                    "ssh_keys": [ssh_key_id],
                    "labels": {
                        "gmab": "true",
                        "gmab-creation-time": str(creation_time),
                        "gmab-lifetime": str(lifetime_minutes)
                    }
                },
                timeout=60  # Server creation can take a bit longer
            )

            if create_response.status_code != 201:
                raise Exception(f"Failed to create server: {create_response.text}")

            server_data = create_response.json()["server"]
            
            return {
                "provider": self.provider_name,
                "instance_id": str(server_data["id"]),
                "label": instance_name,
                "ip": server_data.get("public_net", {}).get("ipv4", {}).get("ip", "No IP Assigned"),
                "status": server_data["status"],
                "region": chosen_region,
                "image": chosen_image,
                "creation_time": creation_time,
                "lifetime_minutes": lifetime_minutes
            }
            
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error when creating server: {str(e)}")
        except Exception as e:
            raise Exception(f"Failed to create Hetzner instance: {str(e)}")

    def terminate_instance(self, instance_identifier):
        """
        Terminate a Hetzner server by ID or label.
        
        Args:
            instance_identifier (str): Either a numeric instance ID or a label
            
        Raises:
            Exception: If the server cannot be found or deleted
        """
        try:
            # If it's not a numeric ID, try to find by label
            if not instance_identifier.isdigit():
                instance_id = self.find_instance_id_by_label(instance_identifier)
                if instance_id is None:
                    raise Exception(f"No instance found with label '{instance_identifier}'")
            else:
                instance_id = instance_identifier

            # Delete the server
            delete_response = requests.delete(
                f"{self.api_url}/servers/{instance_id}",
                headers=self.headers,
                timeout=30
            )

            if delete_response.status_code not in (200, 204):
                raise Exception(f"Failed to delete server: {delete_response.text}")
                
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error when terminating server: {str(e)}")
        except Exception as e:
            raise Exception(f"Failed to terminate Hetzner instance: {str(e)}")

    def list_instances(self):
        """
        List all Hetzner servers tagged with 'gmab'.
        
        Returns:
            list: List of instance dictionaries
            
        Raises:
            Exception: If listing servers fails
        """
        try:
            response = requests.get(
                f"{self.api_url}/servers",
                headers=self.headers,
                params={"label_selector": "gmab"},
                timeout=30
            )

            if response.status_code != 200:
                raise Exception(f"Failed to list servers: {response.text}")

            instances = []
            for server in response.json()["servers"]:
                creation_time, lifetime_minutes, is_expired = self._get_instance_expiry_info(server.get("labels", {}))
                
                # Modify status to include expiry information
                base_status = server["status"]
                status = f"{base_status} (expired)" if is_expired else base_status

                instances.append({
                    "provider": self.provider_name,
                    "instance_id": str(server["id"]),
                    "label": server["name"],
                    "ip": server.get("public_net", {}).get("ipv4", {}).get("ip", "No IP Assigned"),
                    "status": status,
                    "region": (
                        server.get("location", {}).get("name")
                        or server.get("datacenter", {}).get("location", {}).get("name")
                        or "unknown"
                    ),
                    "image": server["image"]["name"],
                    "creation_time": creation_time,
                    "lifetime_minutes": lifetime_minutes,
                    "is_expired": is_expired
                })

            return instances
            
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error when listing servers: {str(e)}")
        except Exception as e:
            raise Exception(f"Failed to list Hetzner instances: {str(e)}")

    def list_expired_instances(self):
        """
        List all expired instances.

        Returns:
            list: List of expired instance dictionaries
        """
        return [inst for inst in self.list_instances() if inst['is_expired']]

    def get_instance_details(self, instance_id):
        """Fetch the full Hetzner server object for the detail view."""
        try:
            resp = requests.get(
                f"{self.api_url}/servers/{instance_id}",
                headers=self.headers,
                timeout=30,
            )
            if resp.status_code != 200:
                raise Exception(f"Failed to get Hetzner server details: {resp.text}")
            return resp.json().get("server", {})
        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error when fetching Hetzner details: {str(e)}")

    def detail_extras(self, raw):
        server_type = raw.get("server_type", {}) or {}
        datacenter = raw.get("datacenter", {}) or {}
        location = raw.get("location", {}) or datacenter.get("location", {}) or {}
        return [
            ("Server type", server_type.get("name")),
            ("Cores", server_type.get("cores")),
            ("Memory (GB)", server_type.get("memory")),
            ("Disk (GB)", server_type.get("disk")),
            ("Datacenter", datacenter.get("name")),
            ("Location", location.get("city") or location.get("name")),
        ]