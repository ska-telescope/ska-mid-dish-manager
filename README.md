Dish Manager
============

[![Documentation Status](https://readthedocs.org/projects/ska-telescope-ska-mid-dish-manager/badge/?version=latest)](https://developer.skao.int/projects/ska-mid-dish-manager/en/latest/?badge=latest)

This device provides master control and rolled-up monitoring of dish. When commanded, it propagates the associated command to the relevant subservient devices and updates its related attributes based on the aggregation of progress reported by those devices.

## Requirements

The system used for development needs to have Python 3 and `pip` installed.

## Installation

### From source

- Clone the repo

```bash
git clone --recursive git@gitlab.com:ska-telescope/ska-mid-dish-manager.git
```

- Install poetry

```bash
pip install poetry
```

Install the dependencies and the package.

```bash
poetry install
```

## Testing

- Run the tests

```bash
make python-test
```

- Lint

```bash
make python-lint
```

## Development

### If ska-tango-operator has not been installed, install it as below

- Deploy the ska-tango-operator to manage pods and their configurations.

```bash
$ helm repo add k8s-helm-repository https://artefact.skao.int/repository/helm-internal
$ kubectl create namespace ska-tango-operator-system
$ helm upgrade --install to k8s-helm-repository/ska-tango-operator -n ska-tango-operator-system
```

### Deploy the chart with simulators

- Deploy the chart with simulator devices
  
```bash
kubectl create namespace dish-manager
```

```bash
$ helm upgrade --install dev charts/ska-mid-dish-manager -n dish-manager -f charts/ska-mid-dish-manager/custom_helm_flags.yaml
```

`ska-tango-base` is disabled in the default ``values.yaml``. It can be enabled by either:
```bash
# editing your custom yaml (already set to true in custom_helm_flags.yaml)
ska-tango-base:
  enabled: true
```

```bash
# or passing it as an extra argument to helm
--set ska-tango-base.enabled=true
```

### Deploy for development

- Deploy the chart, but replace the dishmanager pod with a development pod for testing DishManager

```bash
$ helm upgrade --install dev charts/ska-mid-dish-manager -n dish-manager \
-f charts/ska-mid-dish-manager/custom_helm_flags.yaml \
--set dev_pod.enabled=true \ # enable devpod for development
--set deviceServers.dishmanager.enabled=false \ # disable dishmanager to use devpod
```

### **Note**
The Helm charts now support both numeric and prefixed dish identifiers.

If you pass **numeric values** (e.g., `001`, `002`), the charts will automatically prefix them with SKA, resulting in Tango device names such as:

```bash
mid-dish/dish-manager/SKA001
```

If you pass **prefixed IDs** (e.g., `SKA001`, `MKT001`), the charts will use them as-is:
```bash
mid-dish/dish-manager/MKT001
```

- Then start DishManager in the commandline

```
/usr/bin/python3 /app/src/ska_mid_dish_manager/devices/DishManagerDS.py 01
```
For dish mananager example usage, consult the [user guide](https://developer.skao.int/projects/ska-mid-dish-manager/en/latest/user_guide/index.html) in the docs.

## Writing documentation

The documentation for this project can be found in the docs folder. To generate the docs locally, run the command below and browse the docs from `docs/build/html/index.html`.

```bash
make docs-build html
```

To remove generated docs in docs/build
```bash
make docs-build clean
```

To test the auto doc generation for the tango interface run
```bash
tangodocgen --auto -o docs/src/api/devices
```

Use the code below to generate the mode transition graph. networkx is not a dependency of
the dish manager, so add it when running the snippet, for example with
``uv run --with networkx --with matplotlib python``:

```python
import matplotlib.pyplot as plt
import networkx as nx

from ska_mid_dish_manager.models.dish_mode_model import DishModeModel

model = DishModeModel()
dm_graph = nx.DiGraph()
dm_graph.add_nodes_from(model.dish_modes)
dm_graph.add_edges_from(model.transitions)

pos = nx.spring_layout(dm_graph)

nx.draw_networkx_nodes(dm_graph, pos)
nx.draw_networkx_labels(dm_graph, pos)
nx.draw_networkx_edges(dm_graph, pos, arrows=True)

plt.show()
```
