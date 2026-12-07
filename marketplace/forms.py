from django import forms

from .models import ProductRequest


class ProductRequestForm(forms.ModelForm):
    class Meta:
        model = ProductRequest
        fields = ('name', 'description', 'image')
        widgets = {
            'name': forms.TextInput(attrs={
                'maxlength': 255,
                'placeholder': 'e.g. Coca-Cola Zero 500 ml',
                'autocomplete': 'off',
                'class': 'mt-1 w-full rounded-xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-800 shadow-sm focus:border-brand-500 focus:outline-none focus:ring-4 focus:ring-brand-500/10',
            }),
            'description': forms.Textarea(attrs={
                'rows': 4,
                'placeholder': 'Brand, size, flavour, or any details that will help us find it.',
                'class': 'mt-1 w-full rounded-xl border border-slate-200 bg-white px-4 py-3 text-sm text-slate-800 shadow-sm focus:border-brand-500 focus:outline-none focus:ring-4 focus:ring-brand-500/10',
            }),
            'image': forms.ClearableFileInput(attrs={
                'accept': 'image/*',
                'class': 'mt-1 block w-full text-sm text-slate-600 file:mr-3 file:rounded-lg file:border-0 file:bg-brand-50 file:px-3 file:py-2 file:text-sm file:font-bold file:text-brand-700 hover:file:bg-brand-100',
            }),
        }

    def clean_name(self):
        return self.cleaned_data['name'].strip()

    def clean_description(self):
        return self.cleaned_data.get('description', '').strip()

    def clean_image(self):
        image = self.cleaned_data.get('image')
        if image and image.size > 5 * 1024 * 1024:
            raise forms.ValidationError('Choose an image smaller than 5 MB.')
        return image
