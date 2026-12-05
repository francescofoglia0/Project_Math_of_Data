import torch
from torch import nn
from torch.nn.functional import cross_entropy
from torch.utils.data import random_split, TensorDataset
from torchvision import datasets, transforms
from torch.nn.modules.batchnorm import _BatchNorm

class Classifier(nn.Module):
    def __init__(self):
        super(Classifier, self).__init__()
        self.inner = nn.Sequential(
            nn.Conv2d(1, 64, kernel_size=4, stride=2, padding=1),
            nn.LeakyReLU(0.2),
            nn.Conv2d(64, 128, kernel_size=4, stride=2, padding=1),
            nn.BatchNorm2d(128),
            nn.LeakyReLU(0.2),
            nn.Flatten(),
            nn.Linear(7 * 7 * 128, 10)  # Adjust output neurons for the number of classes in your dataset
        )

    def forward(self, x):
        return self.inner(x)


@torch.no_grad()
def evaluate(model, data_loader=None):
    device = next(model.parameters()).device
    transform=transforms.Compose([transforms.ToTensor(),
                                  transforms.Normalize((0.1307,), (0.3081,))])
    
    if data_loader is None:
        test_dataset = datasets.MNIST('data', train=False, download=True, transform=transform)
        data_loader = torch.utils.data.DataLoader(
            test_dataset, batch_size=512,
        )
    
    # Evaluate on the supplied data, or the official test set by default.
    correct = 0
    total = 0
    model.eval()
    for img, label in data_loader:
        img, label = img.to(device), label.to(device)
        output = model(img)

        #Track accuracy
        correct += (torch.argmax(output, dim=-1) == label).sum().item()
        total += label.shape[0]

    return float(correct/total)


def mnist_loaders():
    """Select one clean train/validation split, reused throughout the experiment."""
    transform=transforms.Compose([transforms.ToTensor(),
                                  transforms.Normalize((0.1307,), (0.3081,))])
    train_dataset = datasets.MNIST('data', train=True, download=True, transform=transform)
    train_dataset, _ = random_split(train_dataset, [0.2, 0.8])
    train_dataset, val_dataset = random_split(train_dataset, [0.9, 0.1])
    train_loader = torch.utils.data.DataLoader(train_dataset, batch_size=64)
    val_loader = torch.utils.data.DataLoader(val_dataset, batch_size=256)
    return train_loader, val_loader


def noisy_mnist_loader(train_dataset, noise_fraction=0.2):
    """Create a fixed noisy-label training loader shared by both fine-tuning runs."""
    if not 0.0 <= noise_fraction <= 1.0:
        raise ValueError('noise_fraction must be between 0 and 1')
    images, labels = zip(*train_dataset)
    images = torch.stack(images)
    labels = torch.tensor(labels, dtype=torch.long)
    count = int(noise_fraction * len(labels))
    positions = torch.randperm(len(labels))[:count]
    offsets = torch.randint(1, 10, (count,))
    labels[positions] = (labels[positions] + offsets) % 10
    return torch.utils.data.DataLoader(
        TensorDataset(images, labels), batch_size=64,
    )


def train_model(model, optimizer, optimize, max_epochs, train_loader=None, val_loader=None):
    """Log validation accuracy each epoch and retain the final parameter values."""
    device = next(model.parameters()).device
    if train_loader is None:
        train_loader, default_val_loader = mnist_loaders()
        if val_loader is None:
            val_loader = default_val_loader
    epoch = 0
    while epoch < max_epochs:
        model.train()
        for img, label in train_loader:
            img, label = img.to(device), label.to(device)
            optimize(model, optimizer, img, label)
        epoch += 1
        if val_loader is not None:
            val_accuracy = evaluate(model, val_loader)
            print(f"Epoch {epoch}/{max_epochs} - validation accuracy: {val_accuracy:.2%}")


@torch.no_grad()
def register_pruning_mask(model, parameter_name, mask):
    """Store a pruning mask as a buffer and apply it to the parameter."""
    module_name, _, name = parameter_name.rpartition('.')
    module = model.get_submodule(module_name)
    parameter = getattr(module, name)
    buffer_name = name + '_mask'
    mask = mask.to(device=parameter.device, dtype=torch.bool)
    if buffer_name in module._buffers:
        module._buffers[buffer_name].logical_and_(mask)
    else:
        module.register_buffer(buffer_name, mask.clone())
    parameter.mul_(module._buffers[buffer_name])


def pruning_masks(model):
    """Return each pruned parameter and its mask, including copied buffers."""
    masks = {}
    for module in model.modules():
        for name, parameter in module.named_parameters(recurse=False):
            mask = module._buffers.get(name + '_mask')
            if mask is not None:
                masks[parameter] = mask
    return masks


@torch.no_grad()
def mask_gradients(masks):
    for parameter, mask in masks.items():
        if parameter.grad is not None:
            parameter.grad.mul_(mask)


@torch.no_grad()
def apply_pruning_masks(masks):
    for parameter, mask in masks.items():
        parameter.mul_(mask)


def weight_sparsity(model):
    """Measure the fraction of zero entries among the model's weights."""
    weights = [parameter for name, parameter in model.named_parameters()
               if 'weight' in name and parameter.requires_grad]
    total = sum(parameter.numel() for parameter in weights)
    zeros = sum((parameter == 0).sum().item() for parameter in weights)
    return zeros / total if total else 0.0

def disable_running_stats(model):
    def _disable(module):
        if isinstance(module, _BatchNorm):
            module.backup_momentum = module.momentum
            module.momentum = 0

    model.apply(_disable)

def enable_running_stats(model):
    def _enable(module):
        if isinstance(module, _BatchNorm) and hasattr(module, "backup_momentum"):
            module.momentum = module.backup_momentum

    model.apply(_enable)
